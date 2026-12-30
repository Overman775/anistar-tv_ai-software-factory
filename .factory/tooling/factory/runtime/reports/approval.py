"""Verify a narrowly scoped continuation after an external decision."""

import re
from copy import deepcopy
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from factory.project.profile_rules import project_check_graph, project_checks
from factory.runtime.commands.evidence import check_receipts
from factory.runtime.contracts import (
    ApprovalRequest,
    CheckResult,
    ExecutionReceipt,
    LockedGraph,
    Node,
    Report,
    State,
)
from factory.runtime.reports import finish_requirements
from factory.runtime.workflow_core import Invalid, graph_identity, require, snapshot
from factory.tasks.contracts import Task
from factory.validation import validation_message

APPROVAL_REQUEST = TypeAdapter[ApprovalRequest](ApprovalRequest)


def bind_request(root: Path, state: State, node: Node, task: Task, report: Report) -> None:
    request = report["approval_request"]
    require(
        node["stage"] == "verify"
        and report["outcome"] == "BLOCKED"
        and report.get("stage_result") == "APPROVAL_REQUIRED"
        and not report.get("observed_source_drift"),
        "Approval requires a current blocked verification",
    )
    action = request["action"]
    require(
        not ({"revision", "added_preimages", "id"} & request.keys()),
        "Approval request runtime identity is assigned by the ledger",
    )
    before = report["files"]
    latest = {
        receipt["spec"]["id"]: receipt
        for receipt in state.get("executions", {}).values()
        if receipt["node_id"] == node["id"] and receipt["dispatch_id"] == report["dispatch_id"]
    }
    failed = [receipt for receipt in latest.values() if receipt["status"] != "PASS"]
    require(
        len(failed) == 1 and failed[0]["status"] == "FAIL",
        "Approval requires a single isolated failed check",
    )
    failed_id = failed[0]["spec"]["id"]
    profile = state["config"]["_project"]["data"]
    policies = project_checks(profile, all_processes=False)
    policy = next(
        (
            check
            for check in policies
            if check["id"] == failed_id and check.get("approval_action") == action
        ),
        None,
    )
    if policy is None:
        raise Invalid("Failed check does not allow this approval action")
    result = failed[0].get("result")
    require(
        result is not None
        and result.get("execution_id") == request.get("execution_id")
        and result in report.get("checks", []),
        "Approval request needs the current failed check receipt",
    )
    require(
        not any(finding.get("blocking") for finding in report.get("findings", [])),
        "Approval cannot resolve a blocking finding",
    )
    deferred = project_check_graph(profile, all_processes=False).affected_by({failed_id})
    required = {check["id"] for check in task["required_checks"] if check["kind"] != "observation"}
    missing = required - latest.keys() - deferred
    require(not missing, "Missing required check before approval: " + ", ".join(sorted(missing)))

    checks = list(report["checks"])
    reported = {check.get("id") for check in checks}
    for check_id, receipt in latest.items():
        if check_id not in reported:
            current = receipt.get("result")
            if current is None:
                raise Invalid(f"Missing runner result before approval: {check_id}")
            checks.append(current)
    check_receipts(root, state, node["id"], checks, complete=False, require_pass=False)
    report["approval_request"] = _bind_candidate(
        root, state, node, task, request, before, policy.get("approval_path_regex")
    )


def _bind_candidate(
    root: Path,
    state: State,
    node: Node,
    task: Task,
    request: ApprovalRequest,
    before: dict[str, str],
    pattern: str | None,
) -> ApprovalRequest:
    files = request["files"]
    added = sorted(set(files) - set(task["scope"]))
    require(
        all(
            pattern is not None and re.fullmatch(pattern, path)
            for path in (files if pattern is not None else added)
        ),
        "Approval candidate outside allowed scope",
    )
    preimages = snapshot(root, added)
    require(
        all(({**before, **preimages})[path] != sha for path, sha in files.items()),
        "Approval request must identify changed files",
    )
    bound: ApprovalRequest = {
        **request,
        "revision": state["revision"],
        "added_preimages": preimages,
    }
    bound["id"] = _identity(state, node, task, before, bound)
    return bound


def _identity(
    state: State, node: Node, task: Task, before: dict[str, str], bound: ApprovalRequest
) -> str:
    return graph_identity(
        [
            state["run_id"],
            node["id"],
            state["nodes"][node["id"]]["dispatch_id"],
            state["graph"]["sources"][task["source"]]["hash"],
            before,
            {key: value for key, value in bound.items() if key != "id"},
        ]
    )


def _retained_engine_receipts(state: State, node: Node) -> dict[str, ExecutionReceipt]:
    attempt = state["nodes"][node["id"]].get("engine_verification")
    require(attempt is not None, "Approval needs the current failed verification")
    assert attempt is not None
    records = state.get("executions", {})
    retained: dict[str, ExecutionReceipt] = {}
    for check_id, execution_id in attempt["receipts"].items():
        receipt = records.get(execution_id)
        require(
            receipt is not None and "result" in receipt,
            f"Approval needs retained receipt for check {check_id}: {execution_id}",
        )
        assert receipt is not None
        retained[check_id] = receipt
    return retained


def bind_engine_request(
    root: Path, state: State, node: Node, task: Task, raw: object
) -> ApprovalRequest:
    try:
        request = APPROVAL_REQUEST.validate_python(raw)
    except ValidationError as exc:
        raise Invalid(
            validation_message("Invalid approval request", exc, APPROVAL_REQUEST)
        ) from None
    require(
        not ({"revision", "added_preimages", "id"} & request.keys()),
        "Approval identity belongs to the ledger",
    )
    retained = _retained_engine_receipts(state, node)
    failures = finish_requirements.controlled_failures(state, node)
    require(len(failures) == 1, "Approval needs one current approval-controlled failure")
    cid = next(iter(failures))
    failed = failures[cid]
    policy = finish_requirements.for_node(state, node, engine=True)
    configured = policy.get("approval_policies", {}).get(cid)
    require(
        configured is not None
        and configured["action"] == request["action"]
        and failed.get("result", {}).get("execution_id") == request["execution_id"],
        "Approval request must name the selected failed check and registered action",
    )
    assert configured is not None
    profile = state["config"]["_project"]["data"]
    required = finish_requirements.independent_approval_checks(profile, node, task, cid)
    observed: list[CheckResult] = [
        record["result"]
        for check_id, record in retained.items()
        if check_id in required or check_id == cid
    ]
    missing = required - {check["id"] for check in observed if check["result"] == "PASS"}
    require(
        not missing,
        "Approval needs passing receipts from every independent required check: "
        + ", ".join(sorted(missing)),
    )
    check_receipts(
        root, state, node["id"], observed, complete=False, require_pass=False, engine=True
    )
    before = {path: failed["after_files"][path] for path in task["scope"]}
    return _bind_candidate(root, state, node, task, request, before, configured.get("path_regex"))


def protect_scope(state: State, task_id: str, added_paths: set[str]) -> None:
    """Protected destinations of an unresolved failed check enter scope through owner approval."""
    if not added_paths:
        return
    nodes = {
        n["id"] for n in state["graph"]["nodes"] if n["task"] == task_id and n["stage"] == "verify"
    }
    latest: dict[tuple[str, str], ExecutionReceipt] = {}
    for record in state.get("executions", {}).values():
        if record["node_id"] in nodes:
            key = record["node_id"], record["spec"]["id"]
            if key not in latest or latest[key]["started_at"] < record["started_at"]:
                latest[key] = record
    failed = {cid for (_, cid), record in latest.items() if record["status"] == "FAIL"}
    for check in project_checks(state["config"]["_project"]["data"], all_processes=False):
        pattern = check.get("approval_path_regex")
        if check["id"] in failed and check.get("approval_action") and pattern:
            require(
                not any(re.fullmatch(pattern, path) for path in added_paths),
                "Failed approval-controlled check: use the bound owner request before adding its candidate destination",
            )


def expanded_graph(state: State, node: Node, request: ApprovalRequest) -> LockedGraph:
    added = request.get("added_preimages", {})
    if not added:
        return state["graph"]
    require(
        not any(
            set(added) & set(task["scope"])
            for key, task in state["graph"]["tasks"].items()
            if key != node["task"]
        ),
        "Approval scope extension overlaps another task",
    )
    graph = deepcopy(state["graph"])
    graph["tasks"][node["task"]]["scope"].extend(added)
    return graph


def validate_resume(
    root: Path, state: State, node: Node, task: Task, request_id: str, evidence: str
) -> ApprovalRequest:
    dispatch = state["nodes"][node["id"]]
    request = dispatch.get("engine_approval")
    if request is not None:
        _retained_engine_receipts(state, node)
        receipt = state.get("executions", {}).get(request["execution_id"])
        require(receipt is not None, "Approval needs the retained failed check receipt")
        assert receipt is not None
        before = {path: receipt["after_files"][path] for path in task["scope"]}
        require(
            receipt["dispatch_id"] == dispatch.get("dispatch_id")
            and receipt in finish_requirements.controlled_failures(state, node).values()
            and request_id == _identity(state, node, task, before, request),
            "Approval no longer belongs to the current failed verification",
        )
    else:
        report = dispatch.get("report")
        require(
            report is not None
            and report["outcome"] == "BLOCKED"
            and report["stage_result"] == "APPROVAL_REQUIRED"
            and report["dispatch_id"] == dispatch.get("dispatch_id")
            and report["source_hash"] == state["graph"]["sources"][task["source"]]["hash"],
            "Need current approval request and explicit authorization evidence",
        )
        assert report is not None
        before = report["files"]
        request = report.get("approval_request")
    require(
        evidence.strip()
        and dispatch["status"] == "blocked"
        and node["stage"] == "verify"
        and request is not None
        and request.get("id") == request_id
        and request.get("revision") == state["revision"],
        "Need current approval request and explicit authorization evidence",
    )
    assert request is not None
    require(
        snapshot(root, [*task["scope"], *request.get("added_preimages", {})])
        == {**before, **request["files"]},
        "Approved files do not match the authorized candidate or other scoped files changed",
    )
    return request
