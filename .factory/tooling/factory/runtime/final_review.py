"""Connect a final Implement assignment to a pinned Code Review result."""

import json
import subprocess
import time
from contextlib import chdir
from pathlib import Path
from typing import Any

from factory.context import context
from factory.database.port import process_work
from factory.database.provider import current_database
from factory.git_environment import checkout_environment
from factory.isolated_runs.binding import control_directory, read_binding
from factory.processes.records import ProcessRun
from factory.review import cycle_runtime, review_run, rule_package, selection
from factory.review.command_plan import resolve_command
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import review_checks
from factory.review.protocol.shapes import LocalSnapshot, ReviewContext
from factory.review.receipt_view import receipt_metadata
from factory.review.render_review_report import render_report_text
from factory.review.report_versions import origin_identity, versioned_report
from factory.review.report_versions import owned_reviews as owned_reviews
from factory.runtime import verifier
from factory.runtime.contracts import (
    Config,
    FinalReview,
    LedgerEvent,
    Node,
    ReviewBinding,
    State,
    agent_key,
)
from factory.runtime.scheduling.intake import configure_verifier as configure_verifier
from factory.runtime.scheduling.intake import has_verifier
from factory.runtime.workflow_config import effective_review_grouping
from factory.runtime.workflow_core import graph_identity, require


def settings(root: Path, config: Config) -> FinalReview | None:
    if not has_verifier(config):
        return None
    launch = config.get("implement", {}).get("review_launch", "auto")
    mode = config.get("review", {}).get("mode", "auto")
    base = None
    if launch != "disabled":
        result = subprocess.run(
            ["git", "--no-optional-locks", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=root,
            env=checkout_environment(),
            check=False,
            capture_output=True,
            text=True,
        )
        require(result.returncode == 0, "Final Code Review requires an accepted Git baseline")
        base = result.stdout.strip()
    cycle: FinalReview = {
        "base_sha": base,
        "launch": launch,
        "mode": mode,
        "grouping": effective_review_grouping(config),
    }
    if base is not None and (control := control_directory()) is not None:
        binding = read_binding(control)
        if trusted := binding.review_policy_base_sha:
            require(
                Path(binding.workspace) == root and binding.base_sha == base,
                "Private Review requires its pinned start and policy baseline",
            )
            cycle["policy_base_sha"] = trusted
    return cycle


def engine_only_checks(state: State, node: Node) -> set[str]:
    """Select required checks whose engine execution can satisfy Review's inherited plan."""
    profile = state["config"]["_project"]["data"]
    review_checks = {
        item["id"]
        for gate in profile.get("gates", [])
        if "code-review.complete" in gate["at"]
        for item in gate.get("checks", [])
    }
    # Review inherits final commands. A filtered slice is absent from its plan,
    # but can still be a prerequisite of a command that Review must run.
    verify_slices = {
        item["id"]
        for gate in profile.get("gates", [])
        if "implement.verify" in gate["at"]
        for item in gate.get("checks", [])
        if item["level"] == "slice"
    }
    return {
        check["id"]
        for check in state["graph"]["tasks"][node["task"]]["required_checks"]
        if check["kind"] != "observation"
        and check["id"] not in review_checks
        and (
            check["execution"].get("runner") == "factory-check"
            or check["id"] in verify_slices
            and check["execution"].get("mode") == "filtered"
            and not check["execution"].get("outputs")
        )
    }


def verification_receipts(state: State, node: Node) -> dict[str, dict[str, str]]:
    return {
        item["id"]: evidence["receipts"]
        for item in state["graph"]["nodes"]
        if item["task"] == node["task"]
        and item["stage"] == "verify"
        and (evidence := state["nodes"][item["id"]].get("engine_verification"))
        and evidence["outcome"] == "PASS"
    }


def request(
    state: State,
    node: Node,
    *,
    engine_verified: frozenset[str] = frozenset(),
    intake_receipts: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    task = state["graph"]["tasks"][node["task"]]
    sources = state["graph"]["sources"]
    criteria = verifier.task_criteria(state, node)
    requirements = [
        {"id": key, "source_id": source_id, "text": item["requirement"]}
        for key, (source_id, item) in criteria.items()
    ] or [{"id": "task-goal", "source_id": task["source"], "text": task["outcome"]}]
    policy = state["config"]["_project"]
    registered = {
        check["id"]: check
        for gate in policy["data"].get("gates", [])
        for check in gate.get("checks", [])
        if set(gate["at"]) & {"code-review.complete", "implement.verify"}
    }
    dependencies = {
        key: [dep for dep in command.get("after", []) if dep not in engine_verified]
        for key, command in registered.items()
    }
    source_context = [
        {
            "id": source_id,
            "locator": verifier.source_locator(state, source_id),
            "content": sources[source_id]["snapshot"],
            "captured_at": state["run_id"],
        }
        for source_id in sorted({task["source"], *(item["source_id"] for item in requirements)})
    ]
    accepted_documents = state["config"].get("_project_documents", {})
    locators = {item["locator"] for item in source_context}
    read_paths = {
        path
        for step in state["graph"]["nodes"]
        if step["task"] == node["task"]
        for path in step.get("read", [])
    }
    source_context.extend(
        {
            "id": f"accepted-document-{index}",
            "locator": Path(path).relative_to(state["workspace"]).as_posix(),
            "content": context.accepted_bytes(state["config"], Path(path)).decode(),
            "captured_at": state["run_id"],
        }
        for index, name in enumerate(sorted(read_paths))
        if name not in locators
        and (path := str(Path(state["workspace"]) / name)) in accepted_documents
    )
    verified = verification_receipts(state, node) if intake_receipts is None else intake_receipts
    if verified:
        source_context.append(
            {
                "id": "runtime-verification-receipts",
                "locator": f"implement:{state['run_id']}/verification",
                "content": json.dumps(verified, sort_keys=True),
                "captured_at": state["run_id"],
            }
        )
    return {
        "mode": "local",
        "target": task["outcome"],
        "base_sha": state["final_review"]["base_sha"],
        "scope_files": sorted(task["scope"]),
        **(
            {"policy_base_sha": trusted}
            if (trusted := state["final_review"].get("policy_base_sha"))
            else {}
        ),
        "project_profile": verifier.profile_path(state),
        **({"implement_verified_checks": sorted(engine_verified)} if engine_verified else {}),
        "additional_checks": [
            {
                "id": check["id"],
                "kind": check["kind"],
                "method": check["method"],
                "execution": check["execution"],
                **({"after": after} if (after := dependencies.get(check["id"])) else {}),
            }
            for check in task["required_checks"]
            if check["kind"] != "observation"
            and not check["execution"].get("outputs")
            and check["execution"].get("mode") != "filtered"
            and check["id"] not in engine_verified
        ],
        **({"policy_decisions": task["policy_decisions"]} if "policy_decisions" in task else {}),
        "context": {
            "sources": source_context,
            "requirements": requirements,
            "limitations": [],
            "pr": None,
        },
        "command_selection_reason": "Registered checks from the accepted project policy apply to this change.",
    }


def binding_key(state: State, node: Node, snapshot_id: str) -> str:
    obligations = verifier.review_obligations(state, node)
    return review_run.ManagedReviewOwner(state["run_id"], node["id"], snapshot_id, obligations).key


def _requirements(context: ReviewContext) -> set[tuple[str, str, str, str]]:
    sources = {item["id"]: (item["locator"], item["content"]) for item in context["sources"]}
    return {
        (entry["id"], entry["text"], *sources[entry["source_id"]])
        for entry in context["requirements"]
    }


def require_manual_context(manifest: dict[str, Any], raw: dict[str, Any]) -> None:
    expected = raw["context"]
    actual = manifest["context"]
    require(
        manifest["target"] == raw["target"]
        and _requirements(actual) == _requirements(expected)
        and {(item["locator"], item["content"]) for item in expected["sources"]}
        <= {(item["locator"], item["content"]) for item in actual["sources"]},
        "Manual Review task or accepted requirements differ from Implement",
    )


def require_manual_plan(manifest: dict[str, Any], raw: dict[str, Any]) -> None:
    decisions = manifest.get("policy_decisions", {})
    expected_decisions = raw.get("policy_decisions", {})
    require(
        all(decisions.get(key) == value for key, value in expected_decisions.items()),
        "Manual Review project decisions differ from Implement",
    )
    projected = {
        **manifest,
        "additional_checks": raw["additional_checks"],
        "policy_decisions": expected_decisions,
    }
    expected = review_checks(projected)
    projected["checks"] = expected
    actual = {check["id"]: check for check in manifest["checks"]}
    require(
        all(
            actual.get(check["id"]) == check
            and resolve_command(manifest, check["id"]).stages
            == resolve_command(projected, check["id"]).stages
            for check in expected
        ),
        "Manual Review does not cover the Implement command plan",
    )


def preferred_mutation_author(
    state: State, node: Node, candidate: LocalSnapshot
) -> dict[str, str] | None:
    observed = {
        path: value["sha256"] if value is not None else "DELETED"
        for path, value in candidate["observed"].items()
    }
    active_handles = {
        item.get("handle")
        for item in state["nodes"].values()
        if item["status"] in {"reserved", "running", "unknown"}
    }
    for writer in state["graph"]["nodes"]:
        if writer["task"] != node["task"] or not set(candidate["files"]) <= set(
            writer.get("owns", [])
        ):
            continue
        dispatch = state["nodes"][writer["id"]]
        handle = dispatch.get("handle")
        report = dispatch.get("report")
        agent = state["graph"]["agents"][agent_key(writer)]
        if (
            agent["role"] != "implementer"
            or dispatch["status"] != "done"
            or not handle
            or handle in active_handles
            or report is None
            or report["files"] != observed
        ):
            continue
        return {
            "handle": handle,
            "role": "implementer",
            "snapshot_id": candidate["id"],
            "profile": dispatch.get("profile", agent["profile"]),
            "instructions": graph_identity(state["config"]["_files"]),
            "context": graph_identity(
                [report["source_hash"], observed, state["config"]["_project"]["hash"]]
            ),
        }
    return None


def require_manual_publication(
    run: ProcessRun,
    report: dict[str, Any],
    manifest: dict[str, Any],
    mode: str,
) -> None:
    status = report["pipeline_status"]
    stage = report.get("completed_stage")
    pinned = run.subject.get("rules_policy")
    if pinned:
        require(
            report.get("rules_policy_id") == pinned["id"], "Review report uses another rule policy"
        )
        if stage == "empty_scope":
            rows = manifest.get("selection", [])
            require(
                status == "COMPLETE"
                and bool(rows)
                and not manifest["scope_files"]
                and not manifest.get("selection_error")
                and all(row["role"] == "excluded" for row in rows)
                and report["selection_summary"] == selection.counts(rows)
                and not report.get("open_prior_findings")
                and not report.get("required_mutation_rechecks")
                and not run.state.facts["rule_package"]["calls"]
                and cycle_runtime.checks_green(run, manifest),
                "Review report does not prove a completely classified empty scope",
            )
            return
        if stage == "checks_failed":
            key = str(report.get("blocked_check") or "")
            receipt = cycle_runtime.receipts(run).get(key)
            require(
                status == "INCOMPLETE"
                and bool(manifest["scope_files"])
                and receipt is not None
                and receipt.get("status") in {"FAIL", "BLOCKED"}
                and receipt.get("snapshot_id") == report["snapshot_id"]
                and receipt.get("tool_id") == key
                and report.get("check_receipts", {}).get(key) == receipt_metadata(receipt)
                and "rule_package" not in run.state.facts,
                "Review check stop needs the current failed receipt before reading",
            )
            assert receipt is not None
            # The pipeline stopped here. The validator counts only audited receipts,
            # including valid BLOCKED results with zero completed commands.
            _, counts, _, _ = validate_tool_results([receipt], manifest)
            require(
                key in counts
                and report.get("stop_reason") == cycle_runtime.check_stop_route(receipt)[0],
                "Review check receipt is invalid",
            )
            return
        if status == "COMPLETE":
            require(
                stage == "reading" and cycle_runtime.checks_green(run, manifest),
                "Review report needs current green receipts and completed reading",
            )
    if status == "COMPLETE":
        levels = {"auto": 0, "low": 1, "medium": 2, "high": 3}
        depth = report.get("decision_route", {}).get("depth")
        require(
            depth in levels and levels[depth] >= levels[mode],
            "Manual Review depth is below the Implement floor",
        )


def public_binding(root: Path, binding: ReviewBinding) -> ReviewBinding:
    previous = binding.get("previous_report")
    if previous is None:
        return binding
    value = binding.copy()
    run_id = binding.get("review_id")
    if run_id is not None:
        try:
            current = current_database().processes.get(root, run_id)
        except ValueError, KeyError, OSError:
            current = None
        if current is not None and (prior := current.subject.get("previous_review")):
            if prior.get("prior_reference_visible") and prior.get("reference") == previous:
                return value
    value.pop("previous_report", None)
    return value


def terminal_reviews(
    root: Path,
    state: State,
    owners: dict[str, review_run.ManagedReviewOwner],
    *,
    cancelling: str | None = None,
) -> list[LedgerEvent]:
    """Reconcile exact child reservations. The caller holds the parent Ledger lock."""
    repo = current_database().processes
    current = state.get("review_bindings", {})
    linked = {b["review_id"] for b in current.values() if "review_id" in b}
    linked.update(
        event["handoff"]
        for event in state["events"]
        if event["event"] == "review_linked" and "handoff" in event
    )
    children = {}
    disposition = {}
    for child, owner in sorted(owners.items()):
        identity = f"{root}: {owner.run_id}/{owner.node_id}/{child}"
        if not repo.exists(root, child):
            require(
                cancelling is not None and child not in linked,
                f"Reconcile missing Review record {identity}",
            )
            disposition[child] = "not_started"
            continue
        run = repo.get(root, child)
        review_run.require_owner(root, run, owner)
        pending = process_work(run)
        require(not pending, f"Reconcile outstanding Review work {identity}: {pending}")
        if cancelling is None:
            binding = current.get(owner.node_id)
            attached = binding is not None and binding["key"] == owner.key
            require(
                run.state.terminal == "completed"
                or (not attached and run.state.terminal == "cancelled"),
                f"Review {identity} has no completed outcome for the parent",
            )
            if attached:
                assert binding is not None
                require_completed_report(run, binding, identity)
        children[child] = run
    # Check all ownership and pending work before cancelling the first child.
    for child, run in children.items():
        if cancelling is not None:
            review_run.cancel_managed_review(root, owners[child], child, cancelling)
            run = repo.get(root, child)
        require(
            run.state.terminal is not None and not process_work(run),
            "Managed Review did not settle its original work",
        )
        assert run.state.terminal is not None
        disposition[child] = run.state.terminal
        children[child] = run
    events: list[LedgerEvent] = []
    for child, status in disposition.items():
        event: LedgerEvent = {
            "event": "review_reconciled",
            "at": time.time(),
            "node": owners[child].node_id,
            "request_id": owners[child].key,
            "handoff": child,
            "status": status,
        }
        if child in children:
            terminal = children[child]
            state_id = graph_identity(["process-state", terminal.state.model_dump()])
            matches = [
                row for row in repo.history(root, child) if row["revision"] == terminal.revision
            ]
            require(
                len(matches) == 1 and matches[0]["state_id"] == state_id,
                f"Review {child} terminal state differs from its transition",
            )
            event["review_revision"] = terminal.revision
            event["review_state_id"] = state_id
            event["review_origin_id"] = origin_identity(terminal)
        if child in children and child not in linked:
            # Recover the observed link for the archive's existing evidence projection.
            events.append(
                {
                    "event": "review_linked",
                    "at": event["at"],
                    "node": owners[child].node_id,
                    "request_id": owners[child].key,
                    "handoff": child,
                    "review_origin_id": event["review_origin_id"],
                }
            )
        events.append(event)
    return events


def require_completed_report(run: ProcessRun, binding: ReviewBinding, identity: str) -> None:
    reference = binding.get("report")
    reason = f"Synchronize the completed Review and its exact report for {identity}"
    require(
        binding.get("review_id") == run.run_id
        and reference is not None
        and reference["snapshot_id"] == binding["snapshot_id"],
        reason,
    )
    assert reference is not None
    actual, report = versioned_report(run, reference["version"])
    require(actual == reference and report["pipeline_status"] == "COMPLETE", reason)


def sync(
    root: Path,
    state: State,
    node: Node,
    binding: ReviewBinding,
    candidate: LocalSnapshot,
    manual_run: str | None,
    *,
    engine_verified: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], ReviewBinding, str]:
    repo = current_database().processes
    launch = state["final_review"]["launch"]
    owner = (
        review_run.ManagedReviewOwner(
            state["run_id"], node["id"], candidate["id"], binding["obligations"]
        )
        if launch == "auto"
        else None
    )
    if owner is not None:
        require(
            binding["key"] == owner.key, "Review binding differs from its owning parent request"
        )
    raw = request(
        state, node, engine_verified=engine_verified, intake_receipts=binding.get("intake_receipts")
    )
    with chdir(root):
        if "review_id" in binding:
            run_id = binding["review_id"]
            require(
                manual_run is None or review_run.identifier(manual_run) == run_id,
                "Another Review is already pinned",
            )
            run = repo.get(root, run_id)
        elif launch == "manual":
            require(manual_run is not None, "Waiting for a manual Code Review ID")
            assert manual_run is not None
            run = repo.get(root, review_run.identifier(manual_run))
        else:
            require(manual_run is None, "Built-in Review owns this node's run")
            opened = review_run.initialize_request(
                raw,
                binding["key"],
                candidate=candidate,
                mode=state["final_review"]["mode"],
                grouping_limits=state["final_review"].get("grouping"),
                preferred_author=preferred_mutation_author(state, node, candidate),
                previous_report=binding.get("previous_report"),
                owner=owner,
            )
            run = repo.get(root, opened["run_id"])
        if owner is not None:
            review_run.require_owner(root, run, owner)
        saved_policy = rule_package.pinned_policy(run)
        manifest = run.subject["manifest"]
        policy = manifest["project_policy"]
        accepted = state["config"]["_project"]
        accepted_root = Path(accepted["path"]).parent
        require(
            (Path(policy["profile_root"]) / policy["manifest"]).as_posix() == raw["project_profile"]
            and policy["profile"] == accepted["data"]
            and all(
                accepted["files"].get(str(accepted_root / path)) == digest
                for path, digest in policy["files"].items()
            ),
            "Review project policy differs from the accepted Implement policy",
        )
        require(
            manifest.get("snapshot_id") == binding["snapshot_id"],
            "Review snapshot differs from Implement",
        )
        require(
            manifest.get("implement_verified_checks", []) == sorted(engine_verified),
            "Review and Implement engine check obligations differ",
        )
        require(
            run.subject.get("tool_revision")
            == (raw.get("policy_base_sha") or candidate["base_sha"]),
            "Review trusted baseline differs from Implement",
        )
        if launch == "manual":
            require(
                run.subject.get("implement_parent") is None, "Manual Review is owned by Implement"
            )
            previous = binding.get("previous_report")
            if previous is not None:
                require(
                    run.subject.get("previous_review", {}).get("reference") == previous,
                    "Manual Review must include the previous accepted report",
                )
            require(
                set(manifest["local_snapshot"]["observed"]) == set(candidate["observed"]),
                "Manual Review scope differs from Implement",
            )
            require_manual_context(manifest, raw)
            require_manual_plan(manifest, raw)
            if "review_id" not in binding:
                expected = rule_package.accepted(
                    root,
                    Path(state["config"]["_path"]).parent,
                    raw.get("policy_base_sha") or candidate["base_sha"],
                    raw["project_profile"],
                    has_scope=bool(selection.visible_paths(candidate.get("selection", []))),
                    grouping=effective_review_grouping(state["config"]),
                )
                require(
                    saved_policy["id"] == expected["id"]
                    and run.subject["review_grouping"]
                    == effective_review_grouping(state["config"]),
                    "Manual Review rules, filters or grouping differ from the accepted Implement policy",
                )
        new: ReviewBinding = {**binding, "review_id": run.run_id}
        new.pop("intake_receipts", None)
        publication: dict[str, Any] | None = None
        if run.state.facts.get("final"):
            reference, report = versioned_report(run)
            prior = new.get("report")
            if launch == "manual" and prior != reference:
                require_manual_publication(run, report, manifest, state["final_review"]["mode"])
            if prior is None or reference["version"] > prior["version"]:
                new["report"] = reference
            publication = {
                "reference": reference,
                "markdown": render_report_text(report, reference),
                **{
                    key: report[key]
                    for key in ("rule_warnings", "behavior_effects", "recheck_summary")
                    if key in report
                },
            }
        return (
            {"run_id": run.run_id, **review_run.inspect(run, manifest), "publication": publication},
            new,
            origin_identity(run),
        )
