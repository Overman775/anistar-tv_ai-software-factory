"""Prepare and validate worker reports and commit their evidence with the terminal transition."""

from __future__ import annotations

from typing import Literal

from factory.runtime import verifier
from factory.runtime.commands.evidence import check_receipts
from factory.runtime.contracts import (
    Node,
    PilotReportBinding,
    Report,
    ReportDraft,
    ReportSubmission,
    State,
    active_commands,
    agent_key,
)
from factory.runtime.history import report_history
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.history.document import render
from factory.runtime.knowledge import case_search
from factory.runtime.observability.usage import Measurement, new_receipts
from factory.runtime.packets.content import packet_confirmed
from factory.runtime.reports import (
    acceptance,
    finish_requirements,
    review_findings,
    role_material,
    transition_gates,
    write_handoff,
)
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling.attempt_graph import advance
from factory.runtime.state_io import parse_report, parse_report_draft
from factory.runtime.workflow_config import check_config
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    graph_identity,
    require,
    snapshot,
)
from factory.runtime.workflow_graph import overlaps
from factory.tasks.contracts import Task


def validate_worker_report(node: Node, role: str | None, report: Report | ReportDraft) -> None:
    require(
        report["stage_result"] != "APPROVAL_REQUIRED" and "approval_request" not in report,
        "Approval belongs to engine verification; use workflow request-approval",
    )
    if (
        node["stage"] == "work"
        and role == "implementer"
        and report["outcome"] == "FAIL"
        and report.get("stage_result") in {"FAIL_CODE", "FAIL_TEST"}
    ):
        require(
            not acceptance.duplicate_check_ids(report.get("checks", [])),
            "Duplicate result check ID",
        )
        require(
            acceptance.has_failure_evidence(report),
            "Failure needs actual evidence; without an artifact provide unsuccessful_attempt "
            "with attempted_work, unmet_requirement and evidence",
        )


def report_scope(
    node: Node, task: Task, report: Report | ReportDraft, deferred_writer: bool
) -> list[str]:
    """Narrow only an intermediate handoff with explicitly bounded inputs."""
    if (
        deferred_writer
        and report.get("outcome") == "PASS"
        and report.get("stage_result") in {"WRITES_READY", "DOCS_UPDATED"}
        and node.get("owns")
        and "handoff_inputs" in node
    ):
        return sorted(
            {p for p in task["scope"] if overlaps([p], node["owns"])} | set(node["handoff_inputs"])
        )
    return task["scope"]


def prepare_report(
    journal: RunJournal,
    node_id: str,
    draft: object,
    receipt_ids: list[str],
    *,
    submit: bool = False,
    expected_generation: int | None = None,
    expected_handle: str | None = None,
    expected_operation_key: str | None = None,
) -> Report:
    """Capture the author's evidence at handoff for its exact running dispatch."""
    with journal.locked(wait=submit):
        state = journal.read()
        node = next((n for n in state["graph"]["nodes"] if n["id"] == node_id), None)
        if node is None or node_id not in state["nodes"]:
            raise Invalid("Unknown report node")
        current = state["nodes"][node_id]
        require(current.get("role") != "tester", "Tester reports are historical and read-only")
        dispatch_id = current.get("dispatch_id")
        pilot_prompt: PilotReportBinding | None = None
        if expected_generation is not None:
            require(
                state.get("epochs", {}).get(agent_key(node), 0) == expected_generation,
                "Report belongs to another session generation",
            )
            require(
                bool(expected_handle) and current.get("handle") == expected_handle,
                "Report belongs to another session",
            )
            latest = next(
                (
                    event
                    for event in reversed(state["events"])
                    if event["event"] == "transport_requested"
                    and event.get("dispatch_id") == dispatch_id
                    and event.get("operation") in {"create", "prompt"}
                ),
                None,
            )
            require(
                submit
                and current.get("prompt_submitted")
                and bool(expected_operation_key)
                and latest is not None
                and latest.get("operation") == "prompt"
                and latest.get("operation_key") == expected_operation_key,
                "Report belongs to another operation",
            )
            require(
                "packet_receipt" not in current or packet_confirmed(current),
                "Acknowledge the packet before submitting a report",
            )
            assert expected_operation_key is not None and expected_handle is not None
            pilot_prompt = {
                "operation_key": expected_operation_key,
                "handle": expected_handle,
                "generation": expected_generation,
            }
        if isinstance(draft, dict):
            if (
                dispatch_id is not None
                and draft.get("run_id") == state["run_id"]
                and draft.get("node_id") == node_id
                and draft.get("dispatch_id") == dispatch_id
            ):
                journal.diagnostic_attempt = (node_id, dispatch_id)
            require("files" not in draft, "Existing evidence cannot be refreshed")
        report = parse_report_draft(draft)
        report.pop("observed_source_drift", None)
        checks = report.get("checks", [])
        task = state["graph"]["tasks"][node["task"]]
        require(len(set(receipt_ids)) == len(receipt_ids), "Duplicate receipt")
        request_id = graph_identity([report, sorted(receipt_ids)])
        previous = current.get("submission")
        if submit and previous is not None and previous["request_id"] == request_id:
            require(
                pilot_prompt is None or previous.get("pilot_prompt") == pilot_prompt,
                "Stored submission belongs to another report ingress",
            )
            return parse_report(
                journal.runs.read_input(journal.root, "submission", previous["report_id"])
            )
        require(
            state["status"] == "active" and current["status"] == "running",
            "Report needs a bound running node",
        )
        require(
            report.get("run_id") == state["run_id"]
            and report.get("dispatch_id") == current["dispatch_id"]
            and report.get("source_hash") == state["graph"]["sources"][task["source"]]["hash"]
            and report.get("node_id") == node_id
            and report.get("task_id", node["task"]) == node["task"]
            and report.get("slice_id", task["slice"]) == task["slice"],
            "Stale report identity",
        )
        acceptance_guard(review_findings.bind_reviewer_identity, state, node, report)
        outcome = report["outcome"]
        require_pass = outcome == "PASS"
        selected_ids = list(receipt_ids)
        selected_checks = {check["id"] for check in checks}
        selected_checks.update(
            record["spec"]["id"]
            for receipt_id in receipt_ids
            if (record := state.get("executions", {}).get(receipt_id)) is not None
        )
        for receipt_id in receipt_ids:
            parent = state.get("executions", {}).get(receipt_id)
            if parent is not None:
                for stage in parent.get("composite_stages", []):
                    child_id = stage["execution_id"]
                    if (
                        child_id in state["executions"]
                        and stage["spec"]["id"] not in selected_checks
                    ):
                        selected_ids.append(child_id)
                        selected_checks.add(stage["spec"]["id"])
        obligations = finish_requirements.for_node(state, node)
        for receipt_id in selected_ids:
            record = state.get("executions", {}).get(receipt_id)
            if record is None or record.get("result") is None:
                raise Invalid("Unknown or incomplete receipt")
            require(record["result"].get("execution_id") == receipt_id, "Receipt ID mismatch")

            require(record["spec"] in obligations["allowed_checks"], "Receipt is not assigned")
            checks.append(record["result"])
        report["checks"] = checks
        validate_worker_report(node, current.get("role"), report)
        check_receipts(
            journal.root, state, node_id, checks, complete=False, require_pass=require_pass
        )
        acceptance_guard(finish_requirements.validate_selection, obligations, checks)
        result = parse_report(
            {
                **report,
                "task_id": node["task"],
                "slice_id": task["slice"],
                "files": snapshot(
                    journal.root,
                    report_scope(
                        node,
                        task,
                        report,
                        obligations["require_writes_ready"] or current.get("role") == "doc-writer",
                    ),
                ),
            }
        )
        if require_pass:
            acceptance_guard(finish_requirements.validate_pass, obligations, result)
            if current.get("role") == "implementer" and node.get("owns"):
                write_handoff.validate(journal.root, state, node, current, result)
        role_material.validate(journal.root, state, node, current, result)
        acceptance_guard(review_findings.validated_registry, state, node, result)
        if verifier.is_verifier(state, node):
            acceptance_guard(review_findings.check_assessments, state, node, result)
            verifier.validate_verifier_report(journal.root, state, node, result)
            if require_pass:
                acceptance_guard(
                    transition_gates.evaluate,
                    state["config"]["_project"]["data"],
                    node,
                    task,
                    result,
                )
        journal.source_drifted(state, task, outcome)
        if submit:
            report_id = graph_identity(["submission", result])
            submission: ReportSubmission = {"request_id": request_id, "report_id": report_id}
            if pilot_prompt is not None:
                submission["pilot_prompt"] = pilot_prompt
            current["submission"] = submission
            path = f".factory/memory/history/{state['run_id']}/submissions/{report_id}.md"
            artifact = Artifact(
                path, "submission", render(result), node_id, current["dispatch_id"], document=result
            )
            journal.save_artifacts(
                state,
                "report_submitted",
                (artifact,),
                node=node_id,
                dispatch_id=current["dispatch_id"],
                result=report_id,
                **(dict(pilot_prompt) if pilot_prompt is not None else {}),
            )
        return result


def _decide(
    state: State, node: Node, task: Task, report: Report
) -> tuple[Literal["pass", "fail"], str]:
    """Record project gates on success and the core stage evidence on every handoff."""
    passed = report["outcome"] == "PASS"
    if passed:
        report["gate_results"] = acceptance_guard(
            transition_gates.evaluate, state["config"]["_project"]["data"], node, task, report
        )
    acceptance_guard(review_findings.apply, state, node, report)
    gate = transition_gates.stage_result(state, node, report)
    report["gate_results"] = [gate, *report.get("gate_results", [])]
    if passed:
        return "pass", "passed"
    if (
        node["stage"] == "review"
        and report["outcome"] == "BLOCKED"
        and report["stage_result"] == "CHECKS_REQUESTED"
    ):
        return "fail", "revise_checks"
    return "fail", "correction"


def finish(
    journal: RunJournal, node_id: str, raw: object, *, usage: list[Measurement] | None = None
) -> None:
    # Runtime facts are derived from current evidence.
    if isinstance(raw, dict):
        raw = {
            key: value
            for key, value in raw.items()
            if key not in {"gate_results", "observed_source_drift"}
        }
    report = parse_report(raw)
    with journal.locked():
        s = journal.read()
        n = next(n for n in s["graph"]["nodes"] if n["id"] == node_id)
        v, task = s["nodes"][node_id], s["graph"]["tasks"][n["task"]]
        require(
            n["agent"] is not None and v.get("role"),
            "Engine verification does not accept worker reports",
        )
        require(v.get("role") != "tester", "Tester reports are historical and read-only")
        recorded = [row.model_dump(mode="json", exclude_none=True) for row in usage or []]
        submission_key = graph_identity(
            ["terminal", report, recorded] if recorded else ["terminal", report]
        )
        if v.get("terminal_input") == submission_key:
            return
        require(v["status"] == "running", "Cannot finish unbound/unknown work")
        if usage:
            profile = s["config"]["profiles"][v["profile"]]
            require(profile["runner"] == "native", "Only native workers accept a usage file")
            known = (
                Measurement.model_validate(row)
                for event in s["events"]
                if event.get("dispatch_id") == v["dispatch_id"]
                for row in event.get("usage", [])
            )
            committed = new_receipts(v.get("handle"), known, usage)
        else:
            committed = []
        require(
            not any(r["node_id"] == node_id for r in active_commands(s).values()),
            "Unresolved command result not passed; reconcile execution before finish",
        )
        src = s["graph"]["sources"][task["source"]]
        require(
            report.get("run_id") == s["run_id"]
            and report.get("dispatch_id") == v["dispatch_id"]
            and report.get("source_hash") == src["hash"]
            and report.get("node_id") == node_id
            and report.get("task_id") == n["task"]
            and report.get("slice_id") == task["slice"],
            "Stale report identity",
        )
        journal.diagnostic_attempt = (node_id, v["dispatch_id"])
        if submission := v.get("submission"):
            require(
                submission["report_id"] == graph_identity(["submission", report]),
                "Superseded report submission",
            )
        acceptance_guard(review_findings.bind_reviewer_identity, s, n, report)
        outcome = report["outcome"]
        if outcome == "PASS":
            for case in report.get("applied_cases", []):
                case_search.verified_case(journal.root, case["report_ref"], history=journal.history)
            require(
                "packet_receipt" not in v or packet_confirmed(v),
                "Confirm native packet before finishing successful work"
                if s["config"]["profiles"][v["profile"]]["runner"] == "native"
                else "Confirm ACP packet before finishing successful work",
            )
            check_config(s)
        acceptance_guard(
            review_findings.consistent,
            report,
            n["stage"] == "review" and v.get("role") != "verifier",
        )
        if journal.source_drifted(s, task, outcome):
            report["observed_source_drift"] = True
        obligations = finish_requirements.for_node(s, n)
        scope = report_scope(
            n, task, report, obligations["require_writes_ready"] or v.get("role") == "doc-writer"
        )
        # A full handoff may also cover unowned task files, but never omit declared inputs.
        full_scope = set(task["scope"]) | set(scope)
        if set(report["files"]) == full_scope:
            scope = sorted(full_scope)
        require(
            report.get("files") == snapshot(journal.root, scope),
            "Stale/incomplete file evidence",
        )
        verifier.validate_verifier_report(journal.root, s, n, report)
        checks = report.get("checks", [])
        findings = report.get("findings", [])
        if outcome == "PASS" and n["stage"] not in {"verify", "review"}:
            for finding in findings:
                require(
                    "blocking" in finding,
                    "Untyped finding",
                )
                require(
                    not finding["blocking"] or finding.get("status") in {"fixed", "dismissed"},
                    "Open blocking finding",
                )
                if finding.get("status") in {"fixed", "dismissed"}:
                    require(finding.get("evidence"), "Finding resolution needs evidence")
        if checks:
            if any(c.get("kind") in {"tests", "static", "build", "codegen"} for c in checks):
                require(
                    "project-checks" in n.get("resources", []),
                    "Command executed without project-checks reservation",
                )
            if outcome == "PASS":
                require(
                    all(acceptance.successful(c) or acceptance.resolved_extra(c) for c in checks),
                    "Failed/incomplete command evidence",
                )
        acceptance_guard(finish_requirements.validate_selection, obligations, checks)
        if outcome == "PASS":
            acceptance_guard(finish_requirements.validate_pass, obligations, report)
        validate_worker_report(n, v.get("role"), report)
        check_receipts(
            journal.root, s, node_id, checks, complete=False, require_pass=outcome == "PASS"
        )
        if outcome == "PASS" and v.get("role") == "implementer" and n.get("owns"):
            write_handoff.validate(journal.root, s, n, v, report)
        role_material.validate(journal.root, s, n, v, report)
        acceptance_guard(review_findings.check_assessments, s, n, report)
        action, decision = _decide(s, n, task, report)
        report_ref, original = report_history.prepare(s, v, report)
        s.setdefault("report_hashes", {})[report_ref["path"]] = report_ref["sha256"]
        s.setdefault("report_index", {})[v["dispatch_id"]] = report_ref
        v.update(
            {
                "status": advance(v, action),
                "terminal_input": submission_key,
                "report": report,
                "report_ref": report_ref,
            }
        )
        # A blocked handoff can leave changes too. Use only engine-verified owned bytes.
        changes = {
            path: report["files"][path]
            for path, before in v.get("initial_owned_files", {}).items()
            if report["files"][path] != before
        }
        journal.save_artifacts(
            s,
            "finished",
            (original,),
            node=node_id,
            dispatch_id=v["dispatch_id"],
            outcome=outcome,
            decision=decision,
            reason=report["summary"],
            **({"owned_changes": changes} if changes else {}),
            **(
                {"usage": [row.model_dump(mode="json", exclude_none=True) for row in committed]}
                if committed
                else {}
            ),
        )
