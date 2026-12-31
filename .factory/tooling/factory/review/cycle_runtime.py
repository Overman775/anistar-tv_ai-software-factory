"""Transitions for the current Review protocol and its covered assignments."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, NamedTuple, cast

from factory.dependency_graph import compile_dependencies
from factory.gates.catalog import core_result
from factory.gates.gate_contract import digest, evidence
from factory.processes import engine
from factory.processes.records import Attempt, ProcessRun
from factory.review import (
    command_execution,
    decisions,
    file_coverage,
    group_actions,
    grouping,
    grouping_owner,
    prior_findings,
    reviewer_jobs,
    test_context,
)
from factory.review.materials import CandidateMaterial
from factory.review.protocol.contracts import identity_errors, wire_identity
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.lenses import validate_lens
from factory.review.protocol.shapes import NormalizedFinding
from factory.review.receipt_view import receipt_map
from factory.runtime.workflow_core import Invalid, graph_identity, require

type PendingCitations = dict[str, dict[str, int]]


def receipts(run: ProcessRun) -> dict[str, Any]:
    return {key: bucket[-1] for key, bucket in run.state.facts.get("checks", {}).items() if bucket}


class CheckProgress(NamedTuple):
    counts: dict[str, int]
    errors: list[str]
    ready: frozenset[str]
    stale: dict[str, str]
    green: bool


def check_progress(
    run: ProcessRun, manifest: dict[str, Any], *, before: str | None = None, history: bool = False
) -> CheckProgress:
    found = receipts(run)
    results, counts, errors, failures = validate_tool_results(list(found.values()), manifest)
    graph = compile_dependencies({c["id"]: c.get("after", []) for c in manifest["checks"]})
    passed = {
        key
        for key in counts
        if results[key]["status"] == "PASS" and found.get(key, {}).get("tool_id") == key
    }
    if before is not None:
        passed &= graph.ancestors(before)
    stale = {}
    if passed and not history:
        stale = command_execution.stale_evidence(
            Path(run.subject["workspace"]),
            manifest,
            run.subject["tool_revision"],
            {key: results[key] for key in sorted(passed)},
        )
    errors.extend(stale.values())
    current = frozenset(passed - graph.affected_by((graph.parents.keys() - passed) | stale.keys()))
    return CheckProgress(
        counts,
        errors,
        graph.ready(current),
        stale,
        not run.state.facts.get("executing")
        and not errors
        and not failures
        and len(current) == len(graph.parents),
    )


def checks_green(run: ProcessRun, manifest: dict[str, Any]) -> bool:
    return check_progress(run, manifest).green


def require_green(run: ProcessRun, manifest: dict[str, Any]) -> None:
    require(
        checks_green(run, manifest), "Review needs current PASS receipts for all mandatory commands"
    )


def _main(run: ProcessRun) -> Attempt | None:
    return next(
        (a for a in reversed(run.state.attempts.get(reviewer_jobs.MAIN, [])) if a.status == "done"),
        None,
    )


def current_main(run: ProcessRun) -> Attempt | None:
    attempt = _main(run)
    if run.state.facts.get("main_basis") != _basis(run):
        return None
    return attempt


def _basis(run: ProcessRun) -> list[object]:
    route = decisions.decision_route(run)
    return [route["revision"], route["depth"]]


def _remaining(run: ProcessRun, node: str, attempts: list[Attempt]) -> bool:
    if node != reviewer_jobs.MAIN:
        return len(attempts) < 2
    basis = _basis(run)
    return (
        sum(
            any(note.get("main_route") == basis for note in attempt.evidence)
            for attempt in attempts
        )
        < 2
    )


def questions(run: ProcessRun) -> dict[str, Any]:
    return cast(dict[str, Any], run.state.facts.setdefault("cycle_questions", {}))


def plan_questions(run: ProcessRun, manifest: dict[str, Any]) -> list[reviewer_jobs.QuestionPlan]:
    return [
        reviewer_jobs.plan_question(run, manifest, saved["question"], saved["assessment"])
        for saved in run.state.facts.get("cycle_questions", {}).values()
    ]


def register_question(
    run: ProcessRun, manifest: dict[str, Any], value: dict[str, Any]
) -> dict[str, Any]:
    main = current_main(run)
    require(main is not None, "An accepted current main Reviewer result must ground the follow-up")
    assert main is not None
    require(
        set(value) <= {"question", "assessment"} and "question" in value,
        "Supply a question and its main assessment",
    )
    plan = reviewer_jobs.plan_question(run, manifest, value["question"], value.get("assessment"))
    question = plan["question"]
    saved = {
        "question": question,
        "assessment": value.get("assessment"),
        "main_dispatch": main.dispatch,
    }
    existing = questions(run).setdefault(question["id"], saved)
    require(
        existing == saved, "Review question ID already binds a different question or assessment"
    )
    return dict(plan)


def _offered(run: ProcessRun, manifest: dict[str, Any], node: str) -> engine.Offer:
    require(
        not run.state.facts.get("followup_executing"), "Reconcile the outstanding Review command"
    )
    if node == reviewer_jobs.MAIN:
        require(
            decisions.decision_route(run)["verification"] is not None,
            "Review needs an accepted verification Decision",
        )
        return engine.Offer(node, "reviewer")
    if group_offer := group_actions.offered(run, node):
        return group_offer
    for plan in plan_questions(run, manifest):
        if plan["assignment"] == node:
            return engine.Offer(node, "reviewer")
    raise Invalid("Review question has no open assignment with this ID")


def managed_offer(
    run: ProcessRun, manifest: dict[str, Any], *, qa_ready: bool
) -> engine.Offer | None:
    """Choose ready semantic work for the one-shot managed Review transport."""
    if not checks_green(run, manifest):
        return None
    route = decisions.decision_route(run)
    if route["verification"] is None or route["depth"] is None:
        return engine.Offer("managed-review-decision", "judge")
    if current_main(run) is None:
        layout = grouping.get(run)
        require(
            layout is None or not layout["required"] and not grouping.closure_errors(run),
            "Managed Review cannot retain a session for grouped continuation",
        )
        return _offered(run, manifest, reviewer_jobs.MAIN)
    plans = plan_questions(run, manifest)
    for plan in plans:
        if (node := plan["assignment"]) and _remaining(run, node, run.state.attempts.get(node, [])):
            return _offered(run, manifest, node)
    if any(plan["action"] != "closed" for plan in plans):
        return None
    return engine.Offer("managed-review-qa", "judge") if qa_ready else None


def managed_packet(run: ProcessRun, manifest: dict[str, Any], worker: Attempt) -> dict[str, Any]:
    if worker.node == "managed-review-decision":
        return decisions.decision_packet(run, manifest)
    if worker.node == "managed-review-qa":
        return {
            **decisions.decision_packet(run, manifest),
            "direction_reports": {
                lens: rows[-1] for lens, rows in run.state.facts.get("reports", {}).items()
            },
            "previous_review": run.subject.get("previous_review"),
            "questions": plan_questions(run, manifest),
            "followup_check_receipts": receipt_map(run.state.facts.get("followup_receipts", {})),
        }
    return packet(run, manifest, worker, managed=True)


def _question(run: ProcessRun, node: str) -> dict[str, Any]:
    return next(
        item["question"]
        for item in questions(run).values()
        if node
        in {
            reviewer_jobs.question_job_id(kind, item["question"])
            for kind in reviewer_jobs.FOLLOWUPS
        }
    )


def reserved_worker(run: ProcessRun, node: str, issued: dict[str, Any]) -> Attempt | None:
    """A saved packet can request capacity only for its own unbound attempt."""
    if run.state.terminal or run.state.paused:
        return None
    worker = run.state.attempts[node][-1]
    key = "attempt" if node.startswith(group_actions.PREFIX) else "dispatch"
    if worker.status == "reserved" and issued[key] == worker.dispatch:
        return worker
    return None


def packet(
    run: ProcessRun, manifest: dict[str, Any], worker: Attempt, *, managed: bool = False
) -> dict[str, Any]:
    if worker.node == reviewer_jobs.MAIN:
        result = reviewer_jobs.main_packet(run, manifest, worker)
        if previous := _main(run):
            result["continuation"] = {
                "previous_dispatch": previous.dispatch,
                "prior_findings": run.state.facts.get("cycle_findings", []),
                "investigate": decisions.decision_packet(run, manifest).get("reintake"),
            }
        return result
    if worker.node.startswith(group_actions.PREFIX):
        return group_actions.packet(run, worker, run.state.facts["rule_package"])
    question = _question(run, worker.node)
    main = _main(run)
    require(main is not None, "The main Reviewer attempt is unavailable")
    assert main is not None
    if worker.node.startswith("reviewer-targeted:"):
        return reviewer_jobs.targeted_packet(
            run,
            manifest,
            worker,
            question,
            main,
            run.state.facts.get("cycle_findings", []),
            isolated=managed,
        )
    if worker.node.startswith("reviewer-independent:"):
        return reviewer_jobs.independent_packet(run, manifest, worker, question, main)
    raise Invalid("Historical Review assignment is read-only")


def _submit_main(run: ProcessRun, manifest: dict[str, Any], value: dict[str, Any]) -> list[str]:
    require(
        set(value) <= {"reports", "test_context"} and isinstance(value.get("reports"), list),
        "Submit the required direction results together on the main ticket",
    )
    registry = {item["id"]: item["criteria"] for item in manifest["assignments"]}
    indexed = {item.get("lens"): item for item in value["reports"] if isinstance(item, dict)}
    require(
        indexed.keys() == registry.keys() and len(indexed) == len(value["reports"]),
        "Missing or duplicate main Review direction",
    )
    reader = CandidateMaterial(run, Path.cwd()).text if "rules_policy" in run.subject else None
    diff, errors = load_diff_context(manifest, read_source=reader)
    _, counts, tool_errors, _ = validate_tool_results(list(receipts(run).values()), manifest)
    issues = [
        *errors,
        *tool_errors,
        *test_context.reading_errors(run, value.get("test_context", {})),
    ]
    findings = []
    corrections = run.state.facts.setdefault("citation_corrections", {})
    for lens, item in indexed.items():
        history = run.state.facts.setdefault("reports", {}).setdefault(lens, [])
        item, confirmed, invalid, pending = _validate_main_direction(
            item, history, manifest, diff, counts, registry, corrections.get(lens, {})
        )
        issues.extend(invalid)
        if pending:
            corrections[lens] = pending
        else:
            corrections.pop(lens, None)
        findings.extend(confirmed)
        history.append(item)
    if not issues:
        run.state.facts["cycle_findings"] = findings
        run.state.facts["main_basis"] = _basis(run)
    return issues


def _validate_main_direction(
    item: dict[str, Any],
    history: list[dict[str, Any]],
    manifest: dict[str, Any],
    diff: dict[str, Any],
    counts: dict[str, int],
    registry: dict[str, list[str]],
    pending: PendingCitations,
) -> tuple[dict[str, Any], list[NormalizedFinding], list[str], PendingCitations]:
    item = retain_findings(item, history, manifest, diff, counts, registry, pending)
    _, confirmed, errors, _ = validate_lens(item, manifest, diff, counts, registry)
    lens = item["lens"]
    verified = {row["finding_id"]: quote_counts(row["evidence"]) for row in confirmed}
    pending = dict(pending)
    if errors and not identity_errors(item, manifest, f"lens {lens}"):
        for row in item["findings"] if isinstance(item.get("findings"), list) else []:
            if (
                isinstance(row, dict)
                and isinstance(key := row.get("finding_id"), str)
                and key.strip()
                and key not in verified
                and (quotes := quote_counts(row.get("evidence")))
            ):
                pending[key] = dict(Counter(pending.get(key, {})) | quotes)
    pending = {
        key: quotes
        for key, quotes in pending.items()
        if Counter(quotes) - verified.get(key, Counter())
    }
    errors.extend(f"Clarify the citation for finding {key} in {lens}" for key in sorted(pending))
    return item, confirmed, errors, pending


def quote_counts(evidence: object) -> Counter[str]:
    if not isinstance(evidence, list):
        return Counter()
    identities: dict[str, set[str]] = defaultdict(set)
    for item in evidence:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind in ("source", "inspection") and "quote" in item:
            identity = graph_identity([item.get("path"), item.get("side", "new"), item.get("line")])
            identities[kind].add(identity)
    return Counter({kind: len(items) for kind, items in identities.items()})


def retain_findings(
    item: dict[str, Any],
    history: list[dict[str, Any]],
    manifest: dict[str, Any],
    diff: dict[str, Any],
    counts: dict[str, int],
    registry: dict[str, list[str]],
    pending: PendingCitations,
) -> dict[str, Any]:
    submitted = item.get("findings")
    if not isinstance(submitted, list) or not history:
        return item
    confirmed = validate_lens(history[-1], manifest, diff, counts, registry)[1]
    findings = list(submitted)
    supplied_gates = item.get("gates")
    gates = (
        {gate.get("gate_id"): gate for gate in supplied_gates if isinstance(gate, dict)}
        if isinstance(supplied_gates, list)
        else {}
    )
    previous_gates = {
        gate.get("gate_id"): gate for gate in history[-1].get("gates", []) if isinstance(gate, dict)
    }
    for finding in confirmed:
        if finding["finding_id"] in pending:
            continue
        original = {
            key: value for key, value in finding.items() if key not in {"found_by", "source_ids"}
        }
        repeated = [
            raw
            for raw in findings
            if isinstance(raw, dict) and raw.get("finding_id") == finding["finding_id"]
        ]
        require(
            all(raw == original for raw in repeated),
            "Review retry cannot rewrite a validated finding",
        )
        if not repeated:
            findings.append(original)
        gate_id = finding.get("gate_id")
        if (
            gate_id in previous_gates
            and gate_id in gates
            and gates[gate_id].get("status") != "FINDING"
        ):
            gates[gate_id] = previous_gates[gate_id]
    if isinstance(supplied_gates, list):
        supplied_gates = [
            gates[gate.get("gate_id")] if isinstance(gate, dict) else gate
            for gate in supplied_gates
        ]
    return {**item, "findings": findings, "gates": supplied_gates}


def worker_action(
    run: ProcessRun,
    manifest: dict[str, Any],
    args: argparse.Namespace,
    value: dict[str, Any],
    *,
    managed: bool = False,
) -> dict[str, Any]:
    worker = None
    if args.action == "assignment":
        require_green(run, manifest)
        offered = _offered(run, manifest, args.id)
        attempts = run.state.attempts.get(args.id, [])
        continuing = (
            args.id == reviewer_jobs.MAIN and current_main(run) is None and _main(run) is not None
        )
        if (
            not attempts
            or attempts[-1].status == "failed"
            or continuing
            and attempts[-1].status == "done"
        ):
            require(_remaining(run, args.id, attempts), "Assignment attempt budget exhausted")
            engine.claim(run, offered, max_attempts=max(3, len(attempts) + 1))
            if args.id == reviewer_jobs.MAIN:
                run.state.attempts[args.id][-1].evidence.append({"main_route": _basis(run)})
        worker = run.state.attempts[args.id][-1]
        require(worker.status in {"reserved", "running", "unknown"}, "Assignment already submitted")
        return packet(run, manifest, worker, managed=managed)
    worker = engine.active(run, args.id, args.dispatch)
    require(
        not worker.node.startswith("reviewer-tester:"), "Historical Review assignment is read-only"
    )
    require(worker.status in {"reserved", "running", "unknown"}, "Review assignment is closed")
    if args.action == "bind":
        require(
            bool(args.handle) and worker.handle in {None, args.handle},
            "Bind the actual session handle",
        )
        isolated = managed and worker.node != reviewer_jobs.MAIN
        reviewer_jobs.validate_session(run, worker, args.handle, isolated=isolated)
        if worker.node == reviewer_jobs.MAIN and (previous := _main(run)):
            require(
                args.handle == previous.handle or bool(args.evidence),
                "Continue the original Reviewer or record why the session is unavailable",
            )
        worker.handle, worker.status = args.handle, "running"
        return {"dispatch": worker.dispatch, "handle": worker.handle}
    require(worker.handle == args.handle, "Use the original Review session binding")
    if args.action in {"note", "lost", "stopped"}:
        require(bool(args.evidence), "Supply the actual observation")
        worker.evidence.append({"observation": args.evidence, "event": args.action})
        if args.action == "lost":
            worker.status = "unknown"
        elif args.action == "stopped":
            worker.status = "failed"
        return {"dispatch": worker.dispatch, "status": worker.status}
    require(
        args.action == "submit" and worker.status == "running" and bool(worker.handle),
        "Submit through the bound live ticket",
    )
    if not managed:  # Protected replies are applied only when their worker is sealed.
        require_green(run, manifest)
    if worker.node == reviewer_jobs.MAIN:
        require(not grouping.closure_errors(run), "; ".join(grouping.closure_errors(run)))
        require(
            any(note.get("main_route") == _basis(run) for note in worker.evidence),
            "Reviewer ticket predates the current Review Decision",
        )
        if managed:
            questions_to_register = value.get("questions", [])
            require(
                isinstance(questions_to_register, list)
                and all(isinstance(item, dict) for item in questions_to_register),
                "Submit Review questions as a list of question and assessment objects",
            )
            value = {key: field for key, field in value.items() if key != "questions"}
        else:
            questions_to_register = []
        errors = _submit_main(run, manifest, value)
    else:
        require(
            not worker.node.startswith(group_actions.PREFIX), "Use group-submit for grouped Review"
        )
        question = _question(run, worker.node)
        require(
            question["id"] not in run.state.facts.get("followup_executing", {}),
            "Reconcile the registered command before submitting its answer",
        )
        reviewer_jobs.record_answer(run, manifest, question, worker, value)
        errors = []
    worker.status = "failed" if errors else "done"
    worker.outcome = "INCOMPLETE" if errors else "COMPLETE"
    if worker.node == reviewer_jobs.MAIN and not errors:
        for item in questions_to_register:
            register_question(run, manifest, item)
    return {"dispatch": worker.dispatch, "status": worker.outcome, "errors": errors}


def pending_commands(
    run: ProcessRun, manifest: dict[str, Any], prefix: list[str]
) -> list[list[str]]:
    route = decisions.decision_route(run)
    if route["verification"] is None or route["depth"] is None:
        commands = [[*prefix, "decision-packet", "--run", run.run_id]]
    else:
        commands = []
    jobs = (
        [reviewer_jobs.MAIN]
        if route["verification"] is not None and current_main(run) is None
        else []
    )
    jobs.extend(group_actions.node(key) for key in grouping.pending(run))
    plans = plan_questions(run, manifest)
    for plan in plans:
        question_id = plan["question"]["id"]
        if (
            plan["action"] == "registered-check"
            and questions(run)[question_id].get("main_dispatch") is not None
        ):
            commands.append([*prefix, "followup-check", "--run", run.run_id, "--id", question_id])
    jobs.extend(plan["assignment"] for plan in plans if plan["assignment"])
    for node in jobs:
        attempts = run.state.attempts.get(node, [])
        last = attempts[-1] if attempts else None
        if last is None or last.status in {"done", "failed"} and _remaining(run, node, attempts):
            commands.append(
                [
                    *prefix,
                    "assignment",
                    "--run",
                    run.run_id,
                    "--id",
                    node,
                    "--request",
                    "REQUEST_ID",
                ]
            )
        elif last.status == "running":
            commands.append(
                [
                    *prefix,
                    "packet",
                    "--run",
                    run.run_id,
                    "--id",
                    node,
                    "--dispatch",
                    last.dispatch,
                    "--handle",
                    last.handle or "HANDLE",
                ]
            )
        elif last.status in {"reserved", "unknown"}:
            commands.append(
                [
                    *prefix,
                    "bind",
                    "--run",
                    run.run_id,
                    "--id",
                    node,
                    "--dispatch",
                    last.dispatch,
                    "--handle",
                    "OBSERVED_HANDLE",
                    "--request",
                    "REQUEST_ID",
                ]
            )
    return commands


def open_owner_criteria(run: ProcessRun) -> list[dict[str, str]]:
    if saved := grouping.get(run):
        return grouping_owner.blocking(run, saved["checkpoints"])
    return []


def enrich_result(
    run: ProcessRun, manifest: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    route = decisions.decision_route(run)
    plans = plan_questions(run, manifest)
    unresolved = [plan["question"]["criterion_id"] for plan in plans if plan["action"] != "closed"]
    working = any(
        attempt.status in {"reserved", "running", "unknown"}
        for attempts in run.state.attempts.values()
        for attempt in attempts
    )
    if not (
        checks_green(run, manifest)
        and route["depth"]
        and current_main(run)
        and not unresolved
        and not working
        and not grouping.closure_errors(run)
        and not open_owner_criteria(run)
    ):
        result = incomplete_result(
            result, manifest, "An assigned Review question or check remains open"
        )
    if result["code_verdict"] == "NEEDS_WORK":
        result["next_action"] = "repair_candidate"
        result["blocking_finding_ids"] = [item["finding_id"] for item in result["findings"]]
    elif result["code_verdict"] == "RETHINK":
        result["next_action"] = "reconsider_approach"
    return {
        **result,
        "decision_route": route,
        "open_criteria": sorted(
            set(unresolved) | {item["criterion_id"] for item in open_owner_criteria(run)}
        ),
        "file_coverage": file_coverage.summarize(
            manifest,
            run.state.facts.get("reports", {}),
            result["findings"],
            read_source=CandidateMaterial(run, Path.cwd()).text,
        ),
        "followup_check_receipts": receipt_map(run.state.facts.get("followup_receipts", {})),
        "question_answers": [
            {"question": plan["question"], "answer": plan["answer"]}
            for plan in plans
            if "answer" in plan
        ],
        "check_receipts": receipt_map(receipts(run)),
    }


def incomplete_result(
    result: dict[str, Any], manifest: dict[str, Any], message: str
) -> dict[str, Any]:
    return {
        **result,
        "pipeline_status": "INCOMPLETE",
        "code_verdict": None,
        "semantic_gap": None,
        "stop_reason": result.get("stop_reason", "evidence_missing"),
        "next_action": result.get("next_action", "obtain_evidence"),
        "gate_result": core_result(
            "code-review.complete",
            str(manifest["review_id"]),
            str(manifest["project_policy"]["sha256"]),
            digest(result),
            [evidence("review-protocol", "BLOCKED", message, [str(manifest["snapshot_id"])])],
        ),
    }


def check_stop_route(value: dict[str, Any]) -> tuple[str, str]:
    if value["status"] == "FAIL":
        return "check_failed", "diagnose_failure"
    if any(
        stage["status"] == "BLOCKED"
        and stage["launched"] is not False
        and value["commands"][stage["command_index"]]["exit_code"] is None
        for stage in value["stages"]
    ):
        return "execution_unknown", "reconcile_check"
    return "evidence_missing", "obtain_evidence"


def publish_check_stop(
    run: ProcessRun,
    manifest: dict[str, Any],
    value: dict[str, Any],
    *,
    origin: dict[str, Any] | None = None,
) -> None:
    if value["status"] not in {"FAIL", "BLOCKED"}:
        return
    stop, action = check_stop_route(value)
    found = receipts(run)
    result = {
        **wire_identity(manifest),
        "pipeline_status": "INCOMPLETE",
        "code_verdict": None,
        "semantic_gap": None,
        "stop_reason": stop,
        "next_action": origin["next_action"] if origin else action,
        "blocked_check": value["tool_id"],
        **(
            {
                "rules_policy_id": run.subject["rules_policy"]["id"],
                "completed_stage": "checks_failed",
            }
            if "rules_policy" in run.subject
            else {}
        ),
        "tool_statuses": {key: item["status"] for key, item in found.items()},
        "check_receipts": receipt_map(found),
        "file_coverage": file_coverage.summarize(manifest, {}, []),
        "findings": [],
    }
    if origin is not None:
        result["check_failure_origin"] = origin
    if previous := run.subject.get("previous_review"):
        result.update(prior_findings.blocked_metadata(previous))
    report = incomplete_result(
        result, manifest, f"Mandatory check {value['tool_id']} is {value['status']}"
    )
    run.state.facts.setdefault("final", []).append({"result": report, "qa": None})
