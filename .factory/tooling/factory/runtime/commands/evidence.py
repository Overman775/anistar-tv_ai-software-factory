"""Validation of runner receipts against the current dispatch and files."""

from pathlib import Path

from factory import file_reader
from factory.database.sqlite.adapter import storage_file
from factory.runtime.commands.conditions import environment_current
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.commands.verification import (
    filtered_report_current,
    is_filtered_make,
    requires_selection,
    selection_error,
)
from factory.runtime.contracts import CheckResult, ExecutionReceipt, State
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
    task = state["graph"]["tasks"][n["task"]]
    v = state["nodes"][node_id]
    for spec in finish_requirements.for_node(state, n, engine=engine)["allowed_checks"]:
        if spec["kind"] == "observation":
            continue
        actual = next((c for c in checks if c.get("id") == spec["id"]), None)
        if actual is None and not complete:
            continue
        if not (actual is not None):
            raise Invalid("Missing required check result")
        if not (isinstance(actual.get("execution_id"), str)):
            raise Invalid("Required command has no runner receipt")
        record = state.get("executions", {}).get(actual["execution_id"])
        if not (record is not None):
            raise Invalid("Required command has no runner receipt")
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
            parent = state["executions"].get(parent_id) or record
            require(
                parent is not record
                and parent["run_id"] == record["run_id"]
                and parent["node_id"] == record["node_id"]
                and parent["dispatch_id"] == record["dispatch_id"]
                and (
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
                    stage["execution_id"] == actual["execution_id"]
                    and stage["spec"] == spec
                    and stage["output"] == record["output"]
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
            (parent_id == original and record["request_id"] == parent["request_id"])
            if parent_id is not None
            else actual["execution_id"] == original,
            "Runner receipt does not match its original request",
        )
        same_check = [
            r
            for r in state["executions"].values()
            if r["node_id"] == node_id
            and r["dispatch_id"] == v["dispatch_id"]
            and r["spec"]["id"] == spec["id"]
        ]
        require(
            same_check[-1] is record,
            "A later command attempt superseded this receipt",
        )
        require(
            record["status"] in ({"PASS"} if require_pass else {"PASS", "FAIL", "BLOCKED"})
            and actual == record.get("result"),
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
            record["status"] == "BLOCKED" or environment_current(root, parent),
            "Runner environment changed since execution",
        )
        check_output(root, state, record)


def check_output(root: Path, state: State, record: ExecutionReceipt) -> None:
    spec = record["spec"]
    passed = record["status"] == "PASS"
    if record["status"] != "BLOCKED" and requires_selection(spec, passed=passed):
        error = selection_error(
            spec,
            record.get("selection"),
            record["files"],
            record.get("verification", []),
            composite_stage="composite_parent" in record and passed,
        )
        require(error is None, error or "")
    if passed and spec["kind"] == "tests" and spec["execution"].get("stages"):
        stages = record.get("composite_stages", [])
        require(
            [stage["spec"]["id"] for stage in stages] == spec["execution"]["stages"]
            and any(stage["spec"]["kind"] == "tests" for stage in stages),
            "Missing passing test stage for composite test command",
        )
        parent = CheckExecution.request_key(
            record["run_id"], record["node_id"], record["dispatch_id"], record["request_id"]
        )
        for stage in stages:
            child = state["executions"].get(stage["execution_id"])
            require(
                child is not None
                and child["status"] == "PASS"
                and child.get("composite_parent") == parent
                and child["spec"] == stage["spec"]
                and child["output"] == stage["output"]
                and child["files"] == record["files"]
                and not child["spec"]["execution"].get("stages"),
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


def active_commands(state: State) -> dict[str, ExecutionReceipt]:
    return {
        key: record
        for key, record in state.get("executions", {}).items()
        if record["status"] == "RUNNING"
    }
