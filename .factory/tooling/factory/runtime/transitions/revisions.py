"""Revise the graph and refresh authorized source documents, preserving work and retry history."""

from __future__ import annotations

import time
from copy import deepcopy
from pathlib import Path
from typing import cast

from factory import file_reader
from factory.context.context import accepted_bytes, accepted_path
from factory.database.provider import current_database
from factory.decisions.decision_contract import preserve_obligations
from factory.project.profile_io import load_profile
from factory.review.report_versions import read_report, required_repair_paths
from factory.runtime import verifier
from factory.runtime.commands.evidence import active_commands, check_receipts
from factory.runtime.contracts import (
    Config,
    Dispatch,
    Graph,
    GraphTopology,
    LockedGraph,
    Node,
    State,
    agent_key,
)
from factory.runtime.reports import approval, review_findings
from factory.runtime.reports.finish_requirements import supplemental_nodes
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling import escalation
from factory.runtime.scheduling.assignment import worker_node
from factory.runtime.scheduling.dispatch import invalidate_for_revision
from factory.runtime.scheduling.escalation_policy import RecoveryBudget
from factory.runtime.workflow_config import (
    check_config,
    document_paths,
    freeze_project,
    reconcile_source_documents,
)
from factory.runtime.workflow_core import acceptance_guard, digest, relative, require, snapshot
from factory.runtime.workflow_graph import (
    ancestors,
    execution_graph,
    overlaps,
    parse_graph,
    settled_investigations,
    validate_assignment_lineage,
    validate_graph,
)
from factory.runtime.workflow_sources import SOURCE, lock_source
from factory.tasks.contracts import Task


def has_prior_dispatch_evidence(state: State, node_id: str) -> bool:
    """Common reservation/correction evidence; callers retain their own policies."""
    return any(
        event.get("node") == node_id and event.get("event") == "reserved"
        for event in state["events"]
    ) or any(
        node_id in record.get("reassigned_nodes", []) or record.get("node_id") == node_id
        for record in state.get("corrections", [])
    )


def validate_assignment_change(
    state: State, graph: GraphTopology, *, managed_correction: bool = False
) -> None:
    validate_assignment_lineage(graph, state["config"], state.get("corrections", []))
    old = state["graph"]
    new_nodes = {n["id"]: n for n in graph["nodes"]}
    old_ids = {n["id"] for n in old["nodes"]}
    old_nodes = {n["id"]: n for n in old["nodes"]}
    for node in (n for n in new_nodes.values() if n["id"] not in old_ids):
        require("diagnostic_probe_for" not in node, "Use the active investigation check request")
        if reference := node.get("diagnosis_for"):
            origin = old_nodes.get(reference["node_id"])
            require(
                managed_correction
                and origin is not None
                and origin["task"] == node["task"]
                and escalation.unresolved_symptom(state, origin) == reference
                and not any(n.get("diagnosis_for") == reference for n in old_nodes.values()),
                "Diagnosis requires the current unresolved symptom",
            )
    for previous in old["nodes"]:
        node_id = previous["id"]
        require(node_id in new_nodes, "Retain stable node IDs/history")
        node = new_nodes[node_id]
        if {"diagnosis_for", "diagnostic_probe_for"} & (previous.keys() | node.keys()):
            require(node == previous, "Keep the original symptom investigation and probe")
        require(
            node["task"] == previous["task"] and node["stage"] == previous["stage"],
            "Keep task/stage identity for existing nodes",
        )
        if not (state["nodes"][node_id]["attempt"] or has_prior_dispatch_evidence(state, node_id)):
            continue
        aid = previous.get("agent")
        if aid is None:
            continue
        assignment = old["agents"][aid]
        require(
            node.get("agent") == aid and graph["agents"].get(aid) == assignment,
            "Started assignments require correct",
        )
        if assignment["role"] not in {"implementer"}:
            continue
        owns = previous.get("owns", [])
        require(set(owns) <= set(node.get("owns", [])), "Keep started assignment ownership")
        for added in (n for n in graph["nodes"] if n["id"] not in old_ids):
            if added["task"] == previous["task"] and overlaps(owns, added.get("owns", [])):
                require(
                    node_id in ancestors(new_nodes, added["id"]),
                    "New overlapping work must follow the started assignment",
                )


def preserve_task_guards(before: Task, after: Task) -> None:
    """Keep checks, scope, risk and independent review across graph changes."""
    previous_checks = {check["id"]: check for check in before["required_checks"]}
    next_checks = {check["id"]: check for check in after["required_checks"]}
    require(
        all(next_checks.get(cid) == check for cid, check in previous_checks.items()),
        "Cannot remove or weaken required checks",
    )
    require(set(after["scope"]) >= set(before["scope"]), "Cannot remove verification scope")
    require(
        ["low", "moderate", "high"].index(after["risk"])
        >= ["low", "moderate", "high"].index(before["risk"]),
        "Cannot weaken risk assessment",
    )
    require(
        not before["independent_review"] or after["independent_review"],
        "Cannot remove independent review",
    )


def expand_scope(journal: RunJournal, task_id: str, paths: list[str], reason: str) -> None:
    with journal.locked():
        state = journal.read()
        require(task_id in state["graph"]["tasks"], "Unknown task")
        require(paths and reason.strip(), "Need added verification paths and reason")
        graph = deepcopy(state["graph"])
        for path in paths:
            relative(journal.root, path)
        task = graph["tasks"][task_id]
        task["scope"] = list(dict.fromkeys([*task["scope"], *paths]))
        for integration in graph["tasks"].values():
            if integration["kind"] == "integration" and task_id in integration.get(
                "depends_on", []
            ):
                integration["scope"] = list(dict.fromkeys([*integration["scope"], *paths]))
        _revise(journal, state, graph, reason)


def revise(
    journal: RunJournal,
    graph: Graph | LockedGraph,
    reason: str,
    *,
    retry_tests: tuple[str, str, str, str] | None = None,
    managed_correction: bool = False,
) -> None:
    with journal.locked():
        require(retry_tests is None, "Tester retries are retired; use registered verification")
        _revise(
            journal,
            journal.read(),
            graph,
            reason,
            managed_correction=managed_correction,
        )


def _failed_gate_writers(state: State, graph: dict[str, Node], node: Node) -> set[str]:
    current = state["nodes"][node["id"]]
    if node["stage"] not in {"verify", "review"} or current["status"] != "blocked":
        return set()
    owners: set[str] = set()
    if escalation.engine_defect(state, node) is None:
        report = current.get("report")
        reference = current.get("report_ref")
        if (
            report is None
            or reference is None
            or not escalation.confirmed_report_failure(report, "static")
        ):
            return set()
        owners = escalation.repair_owners(state, node, reference)
    # Preserve the candidate's writers without assigning an ambiguous failure.
    tasks = set(review_findings.review_tasks(state, node["task"]))
    predecessors = {
        parent
        for parent in ancestors(graph, node["id"])
        if graph[parent]["task"] in tasks and graph[parent].get("owns")
    }
    return owners & predecessors or predecessors


def _rejected_writers(journal: RunJournal, state: State) -> set[str]:
    """Keep rejected work attached to its author until correction or a new passing gate."""
    graph = {node["id"]: node for node in state["graph"]["nodes"]}
    writers = {
        stop["node_id"]
        for stop in state.get("escalation_stops", {}).values()
        if stop["kind"] == "quality"
    }
    for node in graph.values():
        key = node["id"]
        writers.update(_failed_gate_writers(state, graph, node))
        binding = state.get("review_bindings", {}).get(key)
        if (
            binding is not None
            and (reference := binding.get("report")) is not None
            and state["nodes"][key]["status"] == "pending"
        ):
            report = read_report(current_database().processes, journal.root, reference)
            if report.get("next_action") == "repair_candidate" and (
                paths := required_repair_paths(report)
            ):
                writers.update(
                    parent
                    for parent in ancestors(graph, key)
                    if paths.intersection(graph[parent].get("owns", []))
                )
    # A gate-only edit may request fresh evidence. Its pending gate still carries
    # the last rejection, but only for writers whose dispatch predated that edit.
    newer_writers: set[str] = set()
    awaiting_gates = {
        key
        for key, node in graph.items()
        if node["stage"] in {"verify", "review"} and state["nodes"][key]["status"] == "pending"
    }
    for event in reversed(state["events"]):
        if not awaiting_gates:
            break
        event_node = event.get("node")
        if event_node is None:
            continue
        if event["event"] == "reserved":
            newer_writers.add(event_node)
        elif event["event"] == "invalidated" and event_node in awaiting_gates:
            previous = event.get("previous")
            if isinstance(previous, dict) and previous.get("status") in {"blocked", "done"}:
                awaiting_gates.remove(event_node)
                if previous.get("status") == "blocked":
                    prior: State = {
                        **state,
                        "nodes": {**state["nodes"], event_node: cast(Dispatch, previous)},
                    }
                    writers.update(
                        _failed_gate_writers(prior, graph, graph[event_node]) - newer_writers
                    )
    return writers


def _revise(
    journal: RunJournal,
    s: State,
    graph: Graph | LockedGraph,
    reason: str,
    *,
    managed_correction: bool = False,
) -> None:
    require(not s.get("pause_reason"), "Run is paused by user")
    require(
        s["status"] == "active" and reason,
        "Need active run and revision reason",
    )
    require(
        not any(v["status"] in {"reserved", "running", "unknown"} for v in s["nodes"].values()),
        "Quiesce runtime before graph revision",
    )
    require(not active_commands(s), "Unresolved project commands")
    check_config(s)
    graph = parse_graph(graph)
    for name, proposal in graph["sources"].items():
        if "hash" not in proposal:
            graph["sources"][name] = SOURCE.validate_python(lock_source(journal.root, proposal))
    new_nodes = validate_graph(graph, s["config"], journal.root)
    old = s["graph"]
    if graph == old:
        return
    for task_id, task in old["tasks"].items():
        if task_id in graph["tasks"]:
            approval.protect_scope(
                s, task_id, set(graph["tasks"][task_id]["scope"]) - set(task["scope"])
            )
    _preserve_test_retry_dependencies(s, new_nodes)
    validate_assignment_change(s, graph, managed_correction=managed_correction)
    require(
        graph["sources"] == old["sources"] and set(graph["tasks"]) == set(old["tasks"]),
        "Revision cannot alter locked tasks/sources; re-intake required",
    )
    strengthened = set()
    for tid, before in old["tasks"].items():
        after = graph["tasks"][tid]
        mutable = {
            "scope",
            "risk",
            "independent_review",
            "reason",
            "required_checks",
            "policy_decisions",
        }
        require(
            {k: v for k, v in before.items() if k not in mutable}
            == {k: v for k, v in after.items() if k not in mutable},
            "Revision cannot alter locked tasks/sources",
        )
        try:
            preserve_obligations(
                s["config"]["_project"]["data"].get("decisions", []),
                before.get("policy_decisions", {}),
                after.get("policy_decisions", {}),
            )
        except ValueError as exc:
            require(False, str(exc))
        preserve_task_guards(before, after)
        if before != after:
            strengthened.add(tid)
    invalidate = set()
    for n in old["nodes"]:
        require(
            n["id"] in new_nodes,
            "Keep stable node identities; do not erase work",
        )
        require(
            n["task"] == new_nodes[n["id"]]["task"] and n["stage"] == new_nodes[n["id"]]["stage"],
            "Keep task/stage identity for existing nodes",
        )
        if worker_node(n) != worker_node(new_nodes[n["id"]]) or (
            n["task"] in strengthened and n["stage"] in {"verify", "review", "accept"}
        ):
            invalidate.add(n["id"])
    rejected_writers = _rejected_writers(journal, s)
    dependencies = execution_graph(new_nodes)
    invalidate = dependencies.affected_by(invalidate) - settled_investigations(s)
    for a, old_assignment in old["agents"].items():
        if a in s["sessions"]:
            require(
                graph["agents"].get(a) == old_assignment,
                "Replace physical session before changing role/profile",
            )
    s["config"] = freeze_project(s["config"], graph, journal.root)
    s["graph"] = {**graph, "sources": old["sources"]}
    s["revision"] += 1
    old_focus = supplemental_nodes(old)
    changed_focus = {
        key for key, node in supplemental_nodes(graph).items() if old_focus.get(key) != node
    }
    check_requests = {
        n["id"]: checks
        for n in graph["nodes"]
        if n["id"] in invalidate
        and n["id"] in s["nodes"]
        and (checks := _targeted_check_request(journal, s, old, new_nodes, n))
    }
    require(
        changed_focus <= {key for authorized in check_requests.values() for key in authorized},
        "Supplemental verification needs a current Judge check request",
    )
    for n in graph["nodes"]:
        s["nodes"].setdefault(n["id"], {"status": "pending", "attempt": 0})
        if n["id"] in invalidate:
            prev = s["nodes"][n["id"]]
            # A technical graph edit is not a free retry of failed work.
            prior_task = old["tasks"][n["task"]]
            current_task = graph["tasks"][n["task"]]
            verify_changed = n["stage"] in {"verify", "review"} and any(
                prior_task.get(field) != current_task.get(field)
                for field in ("scope", "required_checks")
            )
            if (
                prev["status"] != "blocked"
                or n["id"] in check_requests
                or (
                    verify_changed
                    and (
                        prev.get("engine_verification", {}).get("outcome") == "FAIL"
                        or prev.get("report", {}).get("outcome") == "FAIL"
                    )
                    and n["task"] not in s.get("escalation_stops", {})
                )
            ):
                updated = invalidate_for_revision(prev, rejected=n["id"] in rejected_writers)
                if updated != prev:
                    s["events"].append(
                        {
                            "at": time.time(),
                            "event": "invalidated",
                            "node": n["id"],
                            "previous": prev,
                        }
                    )
                    s["nodes"][n["id"]] = updated
    if managed_correction:
        s["events"].append(dict(at=time.time(), event="correction_graph", previous_graph=old))
    journal.save(s, "revised", reason=reason, previous_graph=old)


def _targeted_check_request(
    journal: RunJournal, state: State, old: Graph | LockedGraph, nodes: dict[str, Node], node: Node
) -> set[str]:
    previous = state["nodes"][node["id"]]
    report = previous.get("report", {})
    if not (
        node["stage"] == "review"
        and state["graph"]["agents"][agent_key(node)]["role"] == "judge"
        and report.get("outcome") == "BLOCKED"
        and report.get("stage_result") == "CHECKS_REQUESTED"
    ):
        return set()
    old_ids = {entry["id"] for entry in old["nodes"]}
    extra = [
        nodes[key]
        for key in ancestors(nodes, node["id"]) - old_ids
        if nodes[key]["stage"] == "verify" and nodes[key].get("required_check_ids")
    ]
    if not extra:
        return set()
    requested = {
        key
        for assessment in report.get("criterion_assessments", {}).values()
        for key in assessment.get("requested_checks", [])
    }
    require(
        {key for item in extra for key in item.get("required_check_ids", [])} == requested,
        "Focused assignment must match the Judge's requested checks",
    )
    extra_ids = {entry["id"] for entry in extra}
    require(set(nodes) - old_ids == extra_ids, "Check request adds only focused verification nodes")
    require(old["agents"] == state["graph"]["agents"], "Check request cannot change agents")
    for previous_node in old["nodes"]:
        replacement = nodes[previous_node["id"]]
        if previous_node["id"] == node["id"]:
            require(
                {key: value for key, value in previous_node.items() if key != "depends_on"}
                == {key: value for key, value in replacement.items() if key != "depends_on"}
                and set(previous_node["depends_on"]) <= set(replacement["depends_on"])
                and set(replacement["depends_on"]) - set(previous_node["depends_on"]) <= extra_ids,
                "Check request only adds review prerequisites",
            )
        else:
            require(
                previous_node == replacement, "Check request cannot change existing assignments"
            )
    task = state["graph"]["tasks"][node["task"]]
    require(old["tasks"][node["task"]] == task, "Check request cannot change task obligations")
    current = snapshot(journal.root, task["scope"])
    require(report.get("files") == current, "Check request candidate changed")
    journal.check_sources(state, task)
    for previous_node in old["nodes"]:
        if (
            previous_node["task"] != node["task"]
            or previous_node["stage"] != "verify"
            or "diagnostic_probe_for" in previous_node
        ):
            continue
        verified = state["nodes"][previous_node["id"]]
        verification = verified.get("engine_verification")
        require(
            verified["status"] == "done"
            and verification is not None
            and verification["outcome"] == "PASS",
            "Check request needs current completed verification",
        )
        assert verification is not None
        check_receipts(
            journal.root,
            state,
            previous_node["id"],
            [state["executions"][key]["result"] for key in verification["receipts"].values()],
            complete=False,
            engine=True,
        )
    require(
        all(entry["task"] == node["task"] for entry in extra),
        "Requested checks must belong to the reviewed task",
    )
    return extra_ids


def _preserve_test_retry_dependencies(state: State, nodes: dict[str, Node]) -> None:
    for event in state["events"]:
        retry = event.get("test_retry")
        if retry is None:
            continue
        tests = retry["node"]
        current = state["nodes"][tests]
        if current["status"] == "pending" and current["attempt"] == retry["attempt"]:
            require(
                tests in nodes and retry["repair_node"] in ancestors(nodes, tests),
                "Keep the Implementer repair dependency for the pending test retry",
            )


def _refresh_config(
    root: Path, old_config: Config, graph: GraphTopology, documents: list[str] | None
) -> Config:
    """Refresh only the accepted documents named in the re-intake authorization."""
    old_policy = old_config["_project"]
    old_data = old_policy["data"]
    new_config = deepcopy(old_config)
    contents = new_config["_documents"]
    hashes = new_config.setdefault("_project_documents", {})
    requested = {str(relative(root, name)) for name in documents or []}
    documents_in_config = document_paths(old_config)
    executable = old_config["_files"].keys() - documents_in_config
    require(
        requested <= (contents.keys() | hashes.keys() | documents_in_config) - executable,
        "Only existing accepted documents may be refreshed",
    )
    replacements = {name: file_reader.read_bytes(Path(name)) for name in sorted(requested)}
    structured = requested & old_policy["files"].keys()
    if structured:
        # Compose only from explicitly authorized replacements and accepted bytes.
        new_policy = acceptance_guard(
            load_profile,
            old_policy["path"],
            resolve=lambda root, rel: accepted_path(new_config, root, rel),
            read_bytes=lambda path: (
                replacements[str(path)]
                if str(path) in replacements
                else accepted_bytes(old_config, path)
            ),
        )
        new_data = new_policy["data"]
        require(
            {k: v for k, v in old_data.items() if k != "decisions"}
            == {k: v for k, v in new_data.items() if k != "decisions"}
            and old_policy["files"].keys() == new_policy["files"].keys(),
            "Only decision definitions or prose may be refreshed within this run",
        )
        new_config["_project"] = new_policy
    for name, raw in replacements.items():
        contents[name] = raw.decode("utf-8")
        if name in new_config["_files"]:
            new_config["_files"][name] = digest(raw)
        if name in hashes:
            hashes[name] = digest(raw)
    return freeze_project(new_config, graph, root)


def reintake(
    journal: RunJournal,
    graph: Graph | LockedGraph,
    reason: str,
    authorization: str,
    *,
    documents: list[str] | None = None,
) -> None:
    graph = parse_graph(graph)
    with journal.locked():
        s = journal.read()
        require(not s.get("pause_reason"), "Run is paused by user")
        require(
            s["status"] == "active" and reason and authorization,
            "Source re-intake requires reason and source/user authorization evidence",
        )
        require(
            not any(v["status"] in {"reserved", "running", "unknown"} for v in s["nodes"].values()),
            "Quiesce workers before re-intake",
        )
        require(
            set(graph["tasks"]) == set(s["graph"]["tasks"])
            and set(graph["sources"]) == set(s["graph"]["sources"]),
            "New tasks/sources need a separate run",
        )
        require(not active_commands(s), "Unresolved project commands")
        rejected_writers = _rejected_writers(journal, s)
        old_config = s["config"]
        s["config"] = _refresh_config(journal.root, old_config, graph, documents)
        check_config(s)
        for tid, before in s["graph"]["tasks"].items():
            after = graph["tasks"][tid]
            try:
                preserve_obligations(
                    s["config"]["_project"]["data"].get("decisions", []),
                    before.get("policy_decisions", {}),
                    after.get("policy_decisions", {}),
                    reintake=True,
                    previous_definitions=old_config["_project"]["data"].get("decisions", []),
                )
            except ValueError as exc:
                require(False, str(exc))
            preserve_task_guards(before, after)
        refreshed_sources = {
            k: lock_source(journal.root, src, check_expected=False)
            for k, src in graph["sources"].items()
        }
        reconcile_source_documents(s["config"], journal.root, refreshed_sources, refresh=True)
        locked_graph: LockedGraph = {**graph, "sources": refreshed_sources}
        require(
            not supplemental_nodes(locked_graph),
            "Named verification checks must be in the applicable task plan for re-intake",
        )
        new_nodes = validate_graph(locked_graph, s["config"], journal.root)
        _preserve_test_retry_dependencies(s, new_nodes)
        validate_assignment_change(s, graph)
        for a in s["sessions"]:
            require(
                graph["agents"].get(a) == s["graph"]["agents"].get(a),
                "Replace session before role/profile change",
            )
        previous, previous_nodes = s["graph"], s["nodes"]
        settled = settled_investigations(s)
        s["graph"], s["revision"] = locked_graph, s["revision"] + 1
        prior_state: State = {**s, "graph": previous, "config": old_config}
        obsolete_questions = {
            node["id"]
            for node in new_nodes.values()
            if verifier.is_verifier(s, node)
            and node["id"] in previous_nodes
            and previous_nodes[node["id"]].get("report", {}).get("outcome") == "BLOCKED"
            and verifier.review_obligations(prior_state, node)
            != verifier.review_obligations(s, node)
        }
        s["nodes"] = {
            n["id"]: (
                previous_nodes[n["id"]]
                if n["id"] in previous_nodes
                and (
                    n["id"] in settled
                    or (
                        previous_nodes[n["id"]]["status"] == "blocked"
                        and n["id"] not in obsolete_questions
                    )
                )
                else invalidate_for_revision(
                    previous_nodes[n["id"]], rejected=n["id"] in rejected_writers
                )
                if n["id"] in previous_nodes
                else {"status": "pending", "attempt": 0}
            )
            for n in graph["nodes"]
        }
        # Re-intake authorizes a new source, not a free retry of a quality
        # failure. Only explicit source-drift blockers gain a recovery route.
        for tid in graph["tasks"]:
            drift_nodes = [
                nid
                for nid, old in previous_nodes.items()
                if old["status"] == "blocked"
                and nid in s["nodes"]
                and next(n for n in graph["nodes"] if n["id"] == nid)["task"] == tid
                and (
                    old.get("report", {}).get("stage_result") == "SOURCE_DRIFT"
                    or old.get("report", {}).get("observed_source_drift")
                )
            ]
            if drift_nodes and tid not in s.get("escalation_stops", {}):
                budget = RecoveryBudget.for_task(s, tid)
                s.setdefault("escalation_stops", {})[tid] = dict(
                    reason=reason,
                    decision="blocked",
                    node_id=drift_nodes[0],
                    node_ids=drift_nodes,
                    kind="source_reintake",
                    cause="recovery",
                    budget_exhausted=budget.remaining <= 0,
                    authorization=authorization,
                )
        journal.save(
            s,
            "source_reintake",
            reason=reason,
            authorization=authorization,
            previous_graph=previous,
            previous_nodes=previous_nodes,
            previous_config=old_config,
        )
