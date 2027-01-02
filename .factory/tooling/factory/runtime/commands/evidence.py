"""Validation of runner receipts against the current dispatch and files."""

from pathlib import Path

from factory import file_reader
from factory.checks.contracts import ExecutableCheck
from factory.database.sqlite.adapter import storage_file
from factory.runtime.commands.conditions import environment_current
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.commands.verification import (
    filtered_report_current,
    is_filtered_make,
    result_error,
)
from factory.runtime.contracts import CheckResult, ExecutionReceipt, Node, State
from factory.runtime.reports import finish_requirements
from factory.runtime.verification import grant_for
from factory.runtime.workflow_core import Invalid, digest, require, snapshot


def check_receipts(
    root: Path,
    state: State,
    node_id: str,
    checks: list[CheckResult],
    *,
    complete: bool = True,
    require_pass: bool = True,
    engine: bool = False,
) -> None:
    n = next(n for n in state["graph"]["nodes"] if n["id"] == node_id)
    allowed = finish_requirements.for_node(state, n, engine=engine)["allowed_checks"]
    assigned = {c["id"]: c for c in allowed if c["kind"] != "observation"}
    latest = latest_commands(state, node_id)
    seen: set[str] = set()
    for actual in checks:
        cid = actual["id"]
        if cid not in assigned:
            require("execution_id" not in actual, "Runner receipt is not assigned")
            continue
        key = actual.get("execution_id")
        if not isinstance(key, str) or (record := state.get("executions", {}).get(key)) is None:
            raise Invalid("Required command has no runner receipt")
        require(latest.get(cid) is record, "Stale or mismatched runner receipt")
        require(cid not in seen, "Selected receipt duplicates a draft check or another receipt")
        seen.add(cid)
        require(actual == record.get("result"), "Runner result changed or not passed")
        check_record(
            root, state, n, assigned[cid], record, require_pass=require_pass, engine=engine
        )
    require(not complete or assigned.keys() <= seen, "Missing required check result")


def latest_commands(state: State, node_id: str) -> dict[str, ExecutionReceipt]:
    ticket = state["nodes"][node_id].get("dispatch_id")
    return {
        rec["spec"]["id"]: rec
        for rec in state.get("executions", {}).values()
        if rec["node_id"] == node_id and rec["dispatch_id"] == ticket
    }


def check_record(
    root: Path,
    state: State,
    n: Node,
    spec: ExecutableCheck,
    record: ExecutionReceipt,
    *,
    require_pass: bool,
    engine: bool,
) -> None:
    """Validate the latest retained attempt against the resolved assignment."""
    node_id = n["id"]
    task = state["graph"]["tasks"][n["task"]]
    v = state["nodes"][node_id]
    actual = record.get("result")
    if actual is None:
        raise Invalid("Missing required check result")
    require(
        record["run_id"] == state["run_id"]
        and record["node_id"] == node_id
        and record["dispatch_id"] == v["dispatch_id"]
        and record["spec"] == spec
        and record["source_hash"] == state["graph"]["sources"][task["source"]]["hash"],
        "Stale or mismatched runner receipt",
    )
    parent = record
    parent_id = record.get("composite_parent")
    if parent_id is not None:
        if parent_id not in state["executions"]:
            raise Invalid("Missing composite parent")
        parent = state["executions"][parent_id]
        execution = CheckExecution(parent_id, parent)
        require(
            (
                parent["status"] == "PASS"
                or (
                    not require_pass
                    and parent["status"] == "FAIL"
                    and record["status"] in {"PASS", "FAIL"}
                )
                or (
                    not require_pass
                    and parent["status"] == "BLOCKED"
                    and record["status"] in {"PASS", "BLOCKED"}
                )
            )
            and record.get("mode") == "full"
            and any(
                execution.matches_stage(stage, record)
                for stage in parent.get("composite_stages", [])
            ),
            "Invalid composite child execution provenance",
        )
    require(
        ("engine_grant" in parent) == engine,
        "Runner receipt has a different execution authority",
    )
    if engine:
        require(
            parent["engine_grant"] == grant_for(state, n, parent),
            "Verification execution grant or source is stale",
        )
    original = CheckExecution.request_key(
        parent["run_id"], node_id, parent["dispatch_id"], parent["request_id"]
    )
    require(
        (parent_id if parent_id is not None else actual["execution_id"]) == original,
        "Runner receipt does not match its original request",
    )
    require(
        record["status"] in ({"PASS"} if require_pass else {"PASS", "FAIL", "BLOCKED"}),
        "Runner result changed or not passed",
    )
    require(
        record["after_files"] == snapshot(root, record["input_scope"])
        and (
            record["status"] != "PASS"
            or all(
                record["files"][p] == record["after_files"][p]
                for p in record["input_scope"]
                if p not in spec["execution"].get("outputs", [])
            )
        ),
        "Runner evidence invalidated by later write",
    )
    require(
        record["status"] == "BLOCKED"
        or environment_current(root, parent, state["config"]["_project"]["data"]),
        "Runner environment changed since execution",
    )
    check_output(root, state, record)


def check_output(root: Path, state: State, record: ExecutionReceipt) -> None:
    spec = record["spec"]
    passed = record["status"] == "PASS"
    result = record.get("result")
    require(
        result is not None and state["executions"].get(result["execution_id"]) is record,
        "Check result provenance differs",
    )
    assert result is not None
    error = result_error(record, result["execution_id"])
    require(error is None, error or "")
    if passed and spec["execution"].get("stages"):
        stages = record.get("composite_stages", [])
        require(
            [stage["spec"]["id"] for stage in stages] == spec["execution"]["stages"]
            and (
                spec["kind"] != "tests" or any(stage["spec"]["kind"] == "tests" for stage in stages)
            ),
            "Missing passing test stage for composite test command",
        )
        execution = CheckExecution(result["execution_id"], record)
        for stage in stages:
            child = state["executions"].get(stage["execution_id"])
            require(
                child is not None and execution.matches_stage(stage, child),
                "Missing or mismatched composite stage receipt",
            )
            assert child is not None
            check_output(root, state, child)
    output = storage_file(root, record["output"])
    require(
        output.is_file() and digest(file_reader.read_bytes(output)) == record.get("output_hash"),
        "Runner output missing or changed",
    )
    if record["status"] != "BLOCKED" and is_filtered_make(record["spec"]["execution"]):
        require(filtered_report_current(output), "Filtered Make report missing or changed")


def check_generated(root: Path, state: State, node_id: str, checks: list[CheckResult]) -> None:
    """An author receipt remains current on explicit generator inputs and outputs."""
    dispatch = state["nodes"][node_id]
    for check in checks:
        execution = check.get("execution", {})
        outputs = execution.get("outputs", [])
        if not outputs:
            continue
        receipt = state.get("executions", {}).get(check.get("execution_id", ""))
        require(
            receipt is not None
            and receipt["run_id"] == state["run_id"]
            and receipt["node_id"] == node_id
            and receipt["dispatch_id"] == dispatch["dispatch_id"]
            and receipt["status"] == "PASS"
            and receipt["result"] == check,
            "Generator receipt is missing or stale",
        )
        assert receipt is not None
        check_output(root, state, receipt)
        declared = sorted(set(execution.get("inputs", []) + outputs))
        require(
            {path: receipt["after_files"][path] for path in declared} == snapshot(root, declared),
            "Generated inputs or outputs changed after the assigned command",
        )
