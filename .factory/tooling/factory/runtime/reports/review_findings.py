"""Task-qualified Judge findings; no model or semantic verdict inference."""

from __future__ import annotations

import re
import time
from copy import deepcopy
from typing import cast

from pydantic import TypeAdapter, ValidationError

from factory.runtime.contracts import (
    Dispatch,
    Finding,
    FindingEvent,
    FindingRecord,
    FindingView,
    Node,
    Report,
    ReportCore,
    State,
    agent_key,
)
from factory.runtime.reports.acceptance import ensure
from factory.validation import validation_message

RECORD = TypeAdapter[FindingRecord](FindingRecord)
EVENT = TypeAdapter[FindingEvent](FindingEvent)

ROLES = {"implementer", "doc-writer", "judge"}
CLOSED = {"fixed", "dismissed"}


def review_tasks(state: State, task_id: str) -> list[str]:
    """Only final integration may review its declared predecessor tasks."""
    task = state["graph"]["tasks"][task_id]
    return [task_id, *task.get("depends_on", [])] if task["kind"] == "integration" else [task_id]


def view(
    state: State, task_id: str, *, include_dependencies: bool = True
) -> dict[str, FindingView]:
    result: dict[str, FindingView] = {}
    integration = state["graph"]["tasks"][task_id]["kind"] == "integration"
    for tid in review_tasks(state, task_id) if include_dependencies else [task_id]:
        for fid, item in state.get("review_findings", {}).get(tid, {}).items():
            value: FindingView = {
                "id": item["id"],
                "status": item["status"],
                "blocking": item["blocking"],
                "owner_role": item["owner_role"],
                "owner_node_id": item["owner_node_id"],
                "summary": item["summary"],
                "evidence": item["evidence"],
            }
            if "reviewed" in item:
                value["reviewed"] = deepcopy(item["reviewed"])
            if "task_id" in item:
                value["task_id"] = item["task_id"]
            if integration:
                value.update({"task_id": tid, "id": fid})
            result[f"{tid}:{fid}" if integration else fid] = value
    return result


def consistent(report: Report, review: bool = False) -> None:
    outcome, stage, verdict = (
        report["outcome"],
        report.get("stage_result", ""),
        report.get("verdict"),
    )
    if stage.startswith("FAIL") or stage == "NEEDS_WORK":
        ensure(outcome == "FAIL", "Contradictory stage_result/outcome")
    if stage.startswith("BLOCKED") or stage == "RETHINK":
        ensure(outcome == "BLOCKED", "Contradictory stage_result/outcome")
    validate_attempt(report)
    if verdict is not None or review:
        expected = {
            "APPROVE": "PASS",
            "NEEDS_WORK": "FAIL",
            "RETHINK": "BLOCKED",
            "BLOCKED_TOOL_ERROR": "BLOCKED",
        }
        pending_defect = (
            review
            and verdict == "NEEDS_WORK"
            and outcome == "BLOCKED"
            and stage == "CHECKS_REQUESTED"
            and any(
                finding.get("status") == "open" and finding.get("blocking") is True
                for finding in report.get("findings", [])
            )
        )
        if not pending_defect and not (
            isinstance(verdict, str) and verdict in expected and (expected[verdict] == outcome)
        ):
            raise ValueError("Contradictory verdict/outcome")


def check_assessments(state: State, node: Node, report: Report) -> None:
    """A Judge can cite one receipt for several criteria and request a registered check."""
    from factory.runtime.workflow_graph import ancestors

    requests_checks = report["stage_result"] == "CHECKS_REQUESTED"
    assessments = report.get("criterion_assessments")
    if assessments is None and not requests_checks:
        return
    ensure(node["stage"] == "review", "Criterion assessments belong to Judge")
    task = state["graph"]["tasks"][node["task"]]
    criteria = set(task["acceptance_ids"]) | {
        "local:" + c["id"] for c in task.get("local_acceptance_criteria", [])
    }
    ensure(
        assessments is not None and set(assessments) == criteria,
        "Judge must assess every assigned criterion",
    )
    assert assessments is not None
    parents = ancestors({n["id"]: n for n in state["graph"]["nodes"]}, node["id"])
    received = {
        key
        for parent in parents
        if (dispatch := state["nodes"][parent])["status"] == "done"
        for key in dispatch.get("engine_verification", {}).get("receipts", {}).values()
        if (receipt := state.get("executions", {}).get(key)) is not None
        and receipt["node_id"] == parent
        and receipt["dispatch_id"] == dispatch.get("dispatch_id")
        and receipt["status"] == "PASS"
        and all(
            path in receipt.get("after_files", {}) and receipt["after_files"][path] == value
            for path, value in report["files"].items()
        )
    }
    assigned_observations = {
        check["id"]
        for check in task["required_checks"]
        if check["kind"] == "observation" and check.get("assessor") == "judge"
    }
    observations = {
        criterion
        for check in report.get("checks", [])
        if check["kind"] == "observation"
        and check["id"] in assigned_observations
        and check.get("result") == "PASS"
        for criterion in check.get("criteria", [])
    }
    requested = set()
    for criterion, assessment in assessments.items():
        ids = assessment.get("requested_checks", [])
        ensure(
            set(assessment["receipts"]) <= received,
            "Judge cited a receipt outside the current candidate",
        )
        ensure(
            assessment["receipts"] or ids or criterion in observations,
            "Judge assessment needs a receipt, assigned observation or specific check",
        )
        requested.update(ids)
    ensure(bool(requested) == requests_checks, "CHECKS_REQUESTED needs a concrete missing check")
    if requested:
        from factory.runtime.reports.finish_requirements import requirements

        focus: Node = {
            "id": node["id"],
            "task": node["task"],
            "stage": "verify",
            "agent": None,
            "depends_on": [],
            "required_check_ids": sorted(requested),
            "resources": ["project-checks"],
        }
        requirements(
            state["config"]["_project"]["data"], focus, task, "engine", registered_only=True
        )


def _new_finding(state: State, node: Node, tid: str, update: Finding) -> FindingRecord:
    """Resolve an unambiguous writer and create an independent registry entry."""
    writers = [
        n
        for n in state["graph"]["nodes"]
        if n["task"] == tid
        and n.get("owns")
        and state["graph"]["agents"][agent_key(n)]["role"] == update.get("owner_role")
    ]
    if not (
        isinstance(update.get("owner_role"), str)
        and update["owner_role"] in ROLES - {"judge"}
        and writers
    ):
        raise ValueError("Invalid finding owner_role")
    owner = update.get("owner_node_id")
    if owner is None:
        ensure(
            tid == node["task"] and len(writers) == 1,
            "Integration or ambiguous finding requires owner_node_id",
        )
        owner = writers[0]["id"]
    ensure(owner in {n["id"] for n in writers}, "Invalid finding owner_node_id")
    if not (isinstance(update.get("summary"), str) and update["summary"].strip()):
        raise ValueError("Missing finding summary")
    try:
        return RECORD.validate_python({**update, "owner_node_id": owner, "history": []})
    except ValidationError as exc:
        raise ValueError(validation_message("Invalid new finding", exc, RECORD)) from None


def _correction_dispatches(state: State, node: Node) -> set[str]:
    """Retain selected evidence through failed or interrupted repairs."""
    node_id = node["id"]
    source = state["graph"]["tasks"][node["task"]]["source"]
    source_hash = state["graph"]["sources"][source]["hash"]
    records = (
        record for record in reversed(state.get("corrections", [])) if record["node_id"] == node_id
    )
    dispatches: set[str] = set()
    events = state["events"]
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if event["event"] == "source_reintake":
            break
        if (retry := event.get("test_retry")) and retry["repair_node"] == node_id:
            dispatches.add(retry["failed_dispatch"])
        if event.get("node") != node_id:
            continue
        if event["event"] == "finished" and event.get("outcome") == "PASS":
            break
        if event["event"] == "correction_decided":
            record = next(records)
            ref = record.get("report_ref")
            if (
                record["kind"] == "quality"
                and ref
                and record["decision"] in {"retry", "escalate"}
                and record["source_hash"] == source_hash
            ):
                dispatches.add(ref["dispatch_id"])
        if event["event"] == "retry" and event.get("stage") != "recovery":
            # Manual retry invalidates the author and the dependent failed checks together.
            for invalidated_index in range(index - 1, -1, -1):
                invalidated = events[invalidated_index]
                if invalidated["event"] != "invalidated":
                    break
                # Invalidation retains a dispatch, whereas other events may retain sessions.
                previous = cast(Dispatch | None, invalidated.get("previous"))
                failed = previous.get("report") if previous is not None else None
                if failed is not None and failed["outcome"] == "FAIL":
                    dispatches.add(failed["dispatch_id"])
    return dispatches


def _reviewer(state: State, node: Node) -> bool:
    role = state["graph"]["agents"][agent_key(node)]["role"]
    return node["stage"] == "review" and role in {"judge", "verifier"}


class FindingHandoffError(ValueError):
    """An invalid draft with a bounded public rejection code."""

    def __init__(
        self,
        message: str,
        code: str,
        finding_id: str | None = None,
        missing: list[str] | None = None,
        check_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.finding_id = finding_id
        self.missing = missing
        self.check_id = check_id


def validate_attempt(report: ReportCore) -> None:
    """Check this field before a draft can become pending or immutable."""
    if "unsuccessful_attempt" in report and (
        report["outcome"] != "FAIL" or report["stage_result"] not in {"FAIL_CODE", "FAIL_TEST"}
    ):
        raise FindingHandoffError(
            "unsuccessful_attempt requires FAIL with FAIL_CODE or FAIL_TEST", "invalid_attempt"
        )


def _changed_identity(finding: Finding, old: FindingRecord) -> str | None:
    for key in ("blocking", "owner_role", "owner_node_id", "summary"):
        if key in finding and dict(finding)[key] != dict(old)[key]:
            return key
    return None


def blocking_severity(finding: Finding, registered: FindingRecord | None) -> bool:
    if "blocking" in finding:
        return finding["blocking"]
    if registered is None:
        raise FindingHandoffError(
            "Missing registered review finding identity. New review finding needs boolean blocking",
            "finding_blocking",
        )
    return registered["blocking"]


def bind_reviewer_identity(state: State, node: Node, report: ReportCore) -> None:
    """Complete open findings on the parsed draft before sealing any evidence."""
    if not _reviewer(state, node):
        return
    allowed = review_tasks(state, node["task"])
    registry = state.get("review_findings", {})
    for finding in report.get("findings", []):
        tid = finding.get("task_id", node["task"])
        fid = finding["id"]
        if tid not in allowed:
            continue
        old = registry.get(tid, {}).get(fid)
        if finding["status"] == "open":
            finding["blocking"] = blocking_severity(finding, old)
        if old is None:
            continue
        field = _changed_identity(finding, old)
        if field is not None:
            qualified = (
                f"{tid}:{fid}"
                if tid != node["task"] and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", tid)
                else fid
            )
            raise FindingHandoffError(
                "Cannot rewrite finding identity or severity",
                "finding_identity",
                qualified,
                [field],
            )


def missing_blocking_findings(state: State, node: Node, report: ReportCore) -> list[str]:
    """Identify registered blocking IDs omitted from a reviewer's report."""
    seen = {(item.get("task_id", node["task"]), item["id"]) for item in report.get("findings", [])}
    return sorted(
        f"{tid}:{fid}" if tid != node["task"] else fid
        for tid in review_tasks(state, node["task"])
        for fid, item in state.get("review_findings", {}).get(tid, {}).items()
        if item["blocking"] and (tid, fid) not in seen
    )


def validate_author_handoff(state: State, node: Node, report: ReportCore) -> None:
    """Check assignment metadata before a draft has trustworthy file evidence."""
    if _reviewer(state, node):
        return
    role = state["graph"]["agents"][agent_key(node)]["role"]
    tid = node["task"]
    owned = state.get("review_findings", {}).get(tid, {})
    seen: set[str] = set()
    for update in report.get("finding_updates", []):
        fid = update["id"]
        if update.get("task_id", tid) != tid:
            raise FindingHandoffError(
                "Finding task must be this task or an integration predecessor", "finding_owner"
            )
        if not re.fullmatch(r"REV-\d+", fid) or fid in seen:
            raise FindingHandoffError("Invalid/duplicate review finding ID", "finding_id")
        seen.add(fid)
        if not update.get("evidence", "").strip():
            raise FindingHandoffError("Review finding needs evidence", "finding_evidence")
        old = owned.get(fid)
        if old is None:
            raise FindingHandoffError("Unknown review finding", "finding_id")
        if (
            role != old["owner_role"]
            or node["id"] != old["owner_node_id"]
            or update["status"] != "ready"
            or old["status"] not in {"open", "ready"}
        ):
            raise FindingHandoffError(
                "Only assigned owner may mark ready; cannot close finding", "finding_owner"
            )
    if any(item.get("id") in owned for item in report.get("findings", [])):
        raise FindingHandoffError(
            "Use finding_updates for tracked review findings", "finding_owner"
        )
    if report["outcome"] != "PASS":
        return
    open_findings = {
        fid: item
        for fid, item in owned.items()
        if item["owner_node_id"] == node["id"]
        and item["owner_role"] == role
        and item["status"] == "open"
        and fid not in seen
    }
    if open_findings:
        dispatches = _correction_dispatches(state, node)
        for fid, item in sorted(open_findings.items()):
            if item.get("reviewed", {}).get("dispatch_id") in dispatches:
                raise FindingHandoffError(
                    f"{tid}:{fid} ({node['id']}) needs finding_updates with status ready and evidence",
                    "finding_missing",
                    fid if re.fullmatch(r"REV-[0-9]{1,20}", fid) else None,
                )


def validated_registry(
    state: State, node: Node, report: Report
) -> dict[str, dict[str, FindingRecord]]:
    """Validate the report and return the next registry without changing state."""
    role = state["graph"]["agents"][agent_key(node)]["role"]
    reviewer = _reviewer(state, node)
    consistent(report, reviewer and role != "verifier")
    validate_author_handoff(state, node, report)
    registry = deepcopy(state.get("review_findings", {}))
    allowed = review_tasks(state, node["task"]) if reviewer else [node["task"]]
    updates = report.get("finding_updates", [])
    incoming = report.get("findings", []) if reviewer else updates
    ensure(not reviewer or not updates, "Reviewer uses findings, not finding_updates")
    seen = set()
    for update in incoming:
        tid, fid, status = (
            update.get("task_id", node["task"]),
            update.get("id"),
            update.get("status"),
        )
        if not (isinstance(tid, str) and tid in allowed):
            raise ValueError("Finding task must be this task or an integration predecessor")
        if not (fid and re.fullmatch("REV-\\d+", fid) and ((tid, fid) not in seen)):
            raise ValueError("Invalid/duplicate review finding ID")
        seen.add((tid, fid))
        items = registry.setdefault(tid, {})
        old = items.get(fid)
        evidence = update.get("evidence")
        if not (isinstance(evidence, str) and evidence.strip()):
            raise ValueError("Review finding needs evidence")
        if reviewer:
            finding = cast(Finding, update)
            ensure(status in {"open", "fixed", "dismissed"}, "Invalid reviewer finding status")
            if old is None:
                ensure(status == "open", "New review finding must start open")
                old = _new_finding(state, node, tid, finding)
                items[fid] = old
            if status == "fixed":
                ensure(
                    old.get("status") in {"ready", "fixed"},
                    "Fix must be handed off before reviewer closes it",
                )
        else:
            assert old is not None  # Assignment metadata was validated above.
        target = state["graph"]["tasks"][tid]
        ensure(
            set(target["scope"]) <= set(report["files"]), "Review lacks finding task file evidence"
        )
        event = EVENT.validate_python(
            dict(
                status=status,
                evidence=evidence,
                node_id=node["id"],
                agent=node["agent"],
                dispatch_id=state["nodes"][node["id"]]["dispatch_id"],
                at=time.time(),
                revision=state["revision"],
                files={p: report["files"][p] for p in target["scope"]},
                source_hash=state["graph"]["sources"][target["source"]]["hash"],
                review_task_id=node["task"],
            )
        )
        old["status"] = event["status"]
        old["evidence"] = event["evidence"]
        old["history"].append(event)
        if reviewer:
            old["reviewed"] = event
    if reviewer and report["outcome"] == "PASS":
        ensure(
            all(
                not item["blocking"] or ((tid, fid) in seen and item["status"] in CLOSED)
                for tid in allowed
                for fid, item in registry.get(tid, {}).items()
            ),
            "Unresolved or omitted blocking review finding",
        )
    return registry


def apply(state: State, node: Node, report: Report) -> None:
    state["review_findings"] = validated_registry(state, node, report)


def gate(state: State, task_id: str, files: dict[str, str], source_hash: str) -> None:
    for item in state.get("review_findings", {}).get(task_id, {}).values():
        if not item["blocking"]:
            continue
        ensure(item["status"] in CLOSED, "Unresolved blocking review finding")
        reviewed = item["reviewed"]
        ensure(
            reviewed["files"] == files
            and reviewed["source_hash"] == source_hash
            and reviewed["revision"] == state["revision"],
            "Stale review finding resolution",
        )
