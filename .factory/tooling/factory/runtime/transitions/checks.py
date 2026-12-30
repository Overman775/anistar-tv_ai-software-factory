"""Reserve command execution and reconcile receipts with the originating dispatch."""

from __future__ import annotations

import os
import time
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from factory.checks.command import CommandExecution
from factory.database.sqlite.adapter import storage_file
from factory.isolated_runs.binding import mutation, require_copy_grant
from factory.project.profile_rules import project_check_graph
from factory.runtime import command_worker, verification
from factory.runtime.commands.conditions import environment_current, record_environment
from factory.runtime.commands.evidence import active_commands, check_output, check_receipts
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.commands.verification import (
    filtered_report_current,
    is_filtered_make,
    requires_selection,
    selection_error,
)
from factory.runtime.contracts import (
    CommandResult,
    EngineVerification,
    ExecutionReceipt,
    Node,
    PendingCheck,
    PilotReportBinding,
    StageFacts,
    State,
)
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.packets.content import pending_packet_confirmations
from factory.runtime.reports import finish_requirements
from factory.runtime.run_journal import RunJournal
from factory.runtime.transport import evidence as transport_evidence
from factory.runtime.workflow_config import check_config
from factory.runtime.workflow_core import Invalid, relative, require, snapshot
from factory.runtime.workflow_graph import validate_graph

if TYPE_CHECKING:
    from subprocess import Popen


class PendingPacketDelivery(Invalid):
    """Native packet acknowledgement is required before reserving a new check."""


def run_check(
    journal: RunJournal,
    node_id: str,
    check_id: str,
    request_id: str | None = None,
    *,
    expected_dispatch: str | None = None,
    pilot_prompt: PilotReportBinding | None = None,
    dry_run: bool = False,
) -> CommandResult | PendingCheck | dict[str, object]:
    """Persist intent, run outside the ledger lock, then reconcile real process facts."""
    process = None
    with (
        mutation(journal.root) if pilot_prompt is not None else nullcontext(),
        nullcontext() if dry_run else journal.locked(wait=pilot_prompt is not None),
    ):
        state = journal.read()
        current = state["nodes"][node_id]
        dispatch_id = current.get("dispatch_id")
        require(current.get("role"), "Check needs a model assignment")
        require(
            expected_dispatch is None or expected_dispatch == dispatch_id,
            "Execution request dispatch is stale",
        )
        require(pilot_prompt is None, "Tester command dispatch is retired; use registered Verify")
        if dispatch_id is not None:
            journal.diagnostic_attempt = (node_id, dispatch_id)
        request_id = check_id if request_id is None else request_id
        executions = state.get("executions", {})
        rid = CheckExecution.request_key(state["run_id"], node_id, dispatch_id, request_id)
        record = executions.get(rid)
        if record is not None:
            require("engine_grant" not in record, "Engine verification is scheduler-owned")
            CheckExecution(rid, record).require_same_check(check_id)
        else:
            record = _check_intent(journal, state, node_id, check_id, rid, request_id)
            if not dry_run:
                process = _reserve_and_launch(journal, state, rid, record)
        if dry_run:
            stages = [stage["spec"] for stage in record.get("composite_stages", [])]
            return {
                "dry_run": True,
                "run_id": state["run_id"],
                "node_id": node_id,
                "dispatch_id": dispatch_id,
                "request_id": request_id,
                "execution_id": rid,
                "existing_result": executions[rid]["status"] if rid in executions else None,
                "stages": [
                    {"check_id": spec["id"], **spec["execution"]}
                    for spec in (stages or [record["spec"]])
                ],
                "input_scope": record["input_scope"],
            }
    return _reconcile_launch(journal, rid, process)


def _reserve_and_launch(
    journal: RunJournal, state: State, rid: str, record: ExecutionReceipt
) -> Popen[bytes] | None:
    output = storage_file(journal.root, record["output"])
    output.parent.mkdir(parents=True, exist_ok=True)
    state.setdefault("executions", {})[rid] = record
    journal.save(state, "check_started", node=record["node_id"], execution_id=rid)
    # Launch only after persisting intent. The supervisor registers ownership
    # under this same lock before starting any project code.
    try:
        return command_worker.launch(journal.root, rid, record)
    except OSError as exc:
        _finish_unstarted(journal, state, rid, record, f"Command supervisor could not start: {exc}")
        return None


def _finish_unstarted(
    journal: RunJournal, state: State, rid: str, record: ExecutionReceipt, reason: str
) -> CommandResult:
    output = storage_file(journal.root, record["output"])
    try:
        with output.open("x", encoding="utf-8") as stream:
            stream.write(reason + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        reason += f". Could not save the launch diagnostic: {exc}"
    return _finish_check(journal, state, rid, record, {}, reason)


def _reconcile_launch(
    journal: RunJournal, rid: str, process: Popen[bytes] | None
) -> CommandResult | PendingCheck:
    if process is not None:
        code = process.wait()
        with journal.locked(wait=True):
            state = journal.read()
            record = state["executions"][rid]
            if record["status"] == "RUNNING" and "owner" not in record:
                reason = (
                    f"Command supervisor exited before claiming ownership (exit {code}). "
                    f"See supervisor log {record['output']}.supervisor.log"
                )
                return _finish_unstarted(journal, state, rid, record, reason)
    return reconcile_check(journal, rid)


def _engine_context(state: State, node_id: str, check_id: str) -> tuple[Node, str, str, str]:
    node = next((item for item in state["graph"]["nodes"] if item["id"] == node_id), None)
    require(node is not None, "Unknown verification node")
    assert node is not None
    verification.require_attempt(state, node)
    dispatch_id = state["nodes"][node_id]["dispatch_id"]
    request_id = "engine:" + check_id
    rid = CheckExecution.request_key(state["run_id"], node_id, dispatch_id, request_id)
    return node, dispatch_id, request_id, rid


def _engine_record(
    journal: RunJournal,
    state: State,
    node: Node,
    check_id: str,
    rid: str,
    request_id: str,
) -> ExecutionReceipt:
    existing = state.get("executions", {}).get(rid)
    if existing is not None:
        CheckExecution(rid, existing).require_same_check(check_id)
        require(existing["request_id"] == request_id, "Verification request identity changed")
        verification.require_current(journal, state, node, existing)
        return existing
    record = _check_intent(journal, state, node["id"], check_id, rid, request_id, engine=True)
    record["engine_grant"] = verification.grant_for(state, node, record)
    return record


def prepare_verification(
    journal: RunJournal, node_id: str, check_id: str
) -> verification.VerificationOperation:
    with mutation(journal.root), journal.locked(wait=True):
        state = journal.read()
        node, dispatch_id, request_id, rid = _engine_context(state, node_id, check_id)
        record = _engine_record(journal, state, node, check_id, rid, request_id)
        return verification.VerificationOperation(
            state["run_id"], node_id, dispatch_id, check_id, record["engine_grant"]
        )


def execute_verification(
    journal: RunJournal, operation: verification.VerificationOperation
) -> CommandResult | PendingCheck:
    process = None
    with mutation(journal.root), journal.locked(wait=True):
        state = journal.read()
        node, dispatch_id, request_id, rid = _engine_context(
            state, operation.node_id, operation.check_id
        )
        require(
            (state["run_id"], dispatch_id) == (operation.run_id, operation.dispatch_id),
            "Verification operation belongs to a stale run or attempt",
        )
        record = _engine_record(journal, state, node, operation.check_id, rid, request_id)
        require(
            record["engine_grant"] == operation.grant,
            "Verification operation inputs, environment or grant changed before reservation",
        )
        if rid not in state.get("executions", {}):
            process = _reserve_and_launch(journal, state, rid, record)
    result = _reconcile_launch(journal, rid, process)
    if result["result"] in {"PASS", "FAIL"}:
        with journal.locked(wait=True):
            state = journal.read()
            check_receipts(
                journal.root,
                state,
                operation.node_id,
                [*_check_results(state, rid)],
                complete=False,
                require_pass=False,
                engine=True,
            )
    return result


def engine_evidence(
    journal: RunJournal, state: State, node: Node, unavailable: dict[str, str]
) -> EngineVerification:
    """Evaluate exactly the required checks using their current physical receipts."""
    obligations = finish_requirements.for_node(state, node, engine=True)
    required = obligations["required_checks"]
    attempt = state["nodes"][node["id"]]
    run, dispatch = state["run_id"], attempt["dispatch_id"]
    retained: dict[str, list[tuple[str, ExecutionReceipt]]] = {}
    for key, record in state.get("executions", {}).items():
        if (record["run_id"], record["node_id"], record["dispatch_id"]) == (
            run,
            node["id"],
            dispatch,
        ):
            retained.setdefault(record["spec"]["id"], []).append((key, record))
    receipts: dict[str, str] = {}
    blockers: dict[str, str] = {}
    failed = False
    for spec in required:
        cid = spec["id"]
        records = retained.get(cid, [])
        if cid in unavailable:
            blockers[cid] = unavailable[cid]
        elif len(records) != 1:
            blockers[cid] = (
                "Missing command receipt" if not records else "Ambiguous command receipts"
            )
        else:
            key, record = records[0]
            result = record.get("result")
            if record["status"] == "BLOCKED":
                blockers[cid] = record.get("error") or "Command evidence blocked"
                if result is not None:
                    receipts[cid] = key
                continue
            if result is None:
                blockers[cid] = "Command has no terminal result"
                continue
            try:
                check_receipts(
                    journal.root,
                    state,
                    node["id"],
                    [result],
                    complete=False,
                    require_pass=False,
                    engine=True,
                )
            except (Invalid, OSError) as exc:
                blockers[cid] = str(exc)
                continue
            receipts[cid] = key
            if record["status"] == "FAIL":
                blockers[cid] = (
                    result.get("evidence", "") or f"Check failed; log {record['output']}"
                )
                failed = True
    if obligations["require_test_receipt"] and not any(
        spec["kind"] == "tests"
        and (receipt_key := receipts.get(spec["id"])) is not None
        and state["executions"][receipt_key]["status"] == "PASS"
        for spec in required
    ):
        for spec in required:
            if spec["kind"] == "tests":
                blockers.setdefault(spec["id"], "Missing passing high-risk test receipt")
    return {
        "outcome": "FAIL" if failed else "BLOCKED" if blockers or not required else "PASS",
        "receipts": receipts,
        "blockers": blockers,
    }


def _check_intent(
    journal: RunJournal,
    state: State,
    node_id: str,
    check_id: str,
    rid: str,
    request_id: str,
    *,
    engine: bool = False,
) -> ExecutionReceipt:
    require(state["status"] == "active", "Run is not active")
    require(not state.get("pause_reason"), "Run is paused by user")

    check_config(state)
    nodes = validate_graph(state["graph"], state["config"], journal.root)
    node, dispatch = nodes[node_id], state["nodes"][node_id]
    require(dispatch["status"] == "running", "Check needs a bound running node")
    pending = pending_packet_confirmations(state)
    if pending:
        raise PendingPacketDelivery(
            f"Wait for outstanding native packet delivery before running checks: {', '.join(pending)}",
        )
    require("project-checks" in node.get("resources", []), "Check needs project-checks reservation")
    require(
        not active_commands(state),
        "Unresolved command; reconcile process before retrying node",
    )
    task = state["graph"]["tasks"][node["task"]]
    journal.check_sources(state, task)
    obligations = finish_requirements.for_node(state, node, engine=engine)
    available = {c["id"]: c for c in obligations["allowed_checks"] if c["kind"] != "observation"}
    require(check_id in available, "Unknown assigned command")
    profile = state["config"]["_project"]["data"]
    if engine or "source" in state["config"]:
        roots = finish_requirements.ordered_commands(profile, list(available.values()))
        require(
            any(check["id"] == check_id for check in roots),
            "Check belongs to a registered composite: " + check_id,
        )
    child_ids = available[check_id]["execution"].get("stages", [])
    require(
        len(set(child_ids)) == len(child_ids)
        and check_id not in child_ids
        and set(child_ids) <= set(available),
        "Composite requires distinct assigned command stages",
    )
    dependencies = project_check_graph(profile).parents
    require(
        not child_ids or {check_id, *child_ids} <= dependencies.keys(),
        "Composite and child checks must be registered",
    )
    require(
        not any(available[cid]["execution"].get("stages") for cid in child_ids),
        "Composite children must be direct commands",
    )
    previous: dict[str, ExecutionReceipt] = {
        r["spec"]["id"]: r
        for r in state.get("executions", {}).values()
        if r["node_id"] == node_id and r["dispatch_id"] == dispatch["dispatch_id"]
    }
    included: set[str] = set()
    for cid in (check_id, *child_ids):
        spec = available[cid]
        execution = spec["execution"]
        cwd = journal.root if execution["cwd"] == "." else relative(journal.root, execution["cwd"])
        require(cwd.is_dir(), "Check cwd does not exist")
        outputs = execution.get("outputs", [])
        require(
            not outputs
            or (
                spec["kind"] == "codegen"
                and set(outputs) <= set(node.get("owns", []))
                and set(outputs) <= set(task["scope"])
            ),
            "Generator outputs must be exact owned task paths",
        )
        for dependency in dependencies.get(cid, ()):
            if dependency in included:
                continue
            prior = previous.get(dependency)
            require(
                prior is not None
                and prior["status"] == "PASS"
                and prior["after_files"] == snapshot(journal.root, prior["input_scope"]),
                "Project check dependency missing/failed/stale: " + dependency,
            )
            assert prior is not None
            owner = state["executions"].get(prior.get("composite_parent", ""), prior)
            require(
                environment_current(journal.root, owner),
                "Project check dependency environment changed: " + dependency,
            )
            check_output(journal.root, state, prior)
        included.add(cid)
    # Freeze all declared inputs and outputs before the first stage starts.
    scope = sorted(
        set(task["scope"]).union(
            *[
                set(available[cid]["execution"].get("inputs", []))
                | set(available[cid]["execution"].get("outputs", []))
                for cid in (check_id, *child_ids)
            ]
        )
    )
    output = f".factory/memory/history/{state['run_id']}/checks/{rid}.log"
    storage_file(journal.root, output)
    record: ExecutionReceipt = {
        "run_id": state["run_id"],
        "node_id": node_id,
        "dispatch_id": dispatch["dispatch_id"],
        "source_hash": state["graph"]["sources"][task["source"]]["hash"],
        "spec": available[check_id],
        "input_scope": scope,
        "files": snapshot(journal.root, scope),
        "status": "RUNNING",
        "started_at": time.time(),
        "request_id": request_id,
        "output": output,
        "environment": {},
        "composite_stages": [
            {
                "execution_id": f"{rid}-{cid}",
                "spec": available[cid],
                "output": f".factory/memory/history/{state['run_id']}/checks/{rid}-{cid}.log",
            }
            for cid in child_ids
        ],
    }
    record["environment"] = record_environment(journal.root, record)
    prior = previous.get(check_id)
    if (
        (engine or "source" in state["config"])
        and prior is not None
        and prior["status"] in {"PASS", "FAIL"}
        and prior["spec"] == record["spec"]
        and prior["files"] == record["files"] == prior.get("after_files")
        and len(prior.get("composite_stages", [])) == len(child_ids)
        and environment_current(journal.root, prior)
    ):
        check_output(journal.root, state, prior)
        raise Invalid(
            f"Check already completed on these inputs; reuse request {prior['request_id']}"
        )
    return record


def reconcile_check(
    journal: RunJournal, rid: str, abandon_unstarted: bool = False
) -> CommandResult | PendingCheck:
    with journal.locked(wait=True):
        state = journal.read()
        record = state.get("executions", {}).get(rid)
        if record is None:
            raise Invalid("Unknown execution")
        if record["status"] != "RUNNING":
            return record["result"]
        execution = CheckExecution(rid, record)
        facts = command_worker.facts(rid, record)
        if facts is None:
            if not abandon_unstarted:
                return execution.pending()
            execution.require_abandonable(owner_registered="owner" in record)
            # The worker needs this same lock to register. A delayed worker sees
            # the terminal receipt and cannot start project code after abandonment.
            facts = {"stages": {}}
        stages = facts["stages"]
        if not isinstance(stages, dict):
            raise Invalid("Invalid execution stage results")
        error = None
        node_id = record["node_id"]
        node = next(n for n in state["graph"]["nodes"] if n["id"] == node_id)
        task = state["graph"]["tasks"][node["task"]]
        if not execution.belongs_to_running_dispatch(state["nodes"][node_id]):
            error = "Execution returned to a stale dispatch"
        else:
            try:
                if "engine_grant" in record:
                    require_copy_grant(journal.root)
                    verification.require_current(journal, state, node, record, allow_paused=True)
                else:
                    check_config(state)
                    journal.check_sources(state, task)
                    require(
                        environment_current(journal.root, record), "Command environment changed"
                    )
            except Invalid as exc:
                error = str(exc)
        return _finish_check(journal, state, rid, record, stages, error)


def _finish_check(
    journal: RunJournal,
    state: State,
    rid: str,
    record: ExecutionReceipt,
    stages: dict[str, StageFacts],
    error: str | None,
) -> CommandResult:
    completed = [record]
    parent_facts = stages.get(rid)
    parent_error = error
    for stage in record.get("composite_stages", []):
        child_id = stage["execution_id"]
        if child_id not in stages:
            if parent_facts and parent_facts["exit_code"] == 0:
                parent_error = (
                    parent_error or f"Missing composite stage evidence: {stage['spec']['id']}"
                )
            continue
        child: ExecutionReceipt = {
            **record,
            "spec": stage["spec"],
            "output": stage["output"],
            "composite_parent": rid,
        }
        child.pop("composite_stages", None)
        child.pop("owner", None)
        child.pop("process_facts", None)
        child_result = _complete_check(journal.root, child_id, child, stages[child_id], error)
        if child_result["result"] == "BLOCKED":
            parent_error = parent_error or f"Composite stage {child_result['id']}: {child['error']}"
        elif child_result["result"] == "FAIL" and parent_facts and parent_facts["exit_code"] == 0:
            parent_error = (
                parent_error or f"Composite result conflicts with stage {child_result['id']}"
            )
        state["executions"][child_id] = child
        completed.append(child)
    if (
        record.get("composite_stages")
        and record["spec"]["kind"] == "tests"
        and parent_facts
        and parent_facts["exit_code"] == 0
        and not any(
            child["spec"]["kind"] == "tests" and child["status"] == "PASS"
            for child in completed[1:]
        )
    ):
        parent_error = parent_error or "Missing passing test stage for composite test command"
    parent = _complete_check(journal.root, rid, record, parent_facts, parent_error)
    node_id = record["node_id"]
    journal.save_artifacts(
        state,
        "check_finished",
        tuple(
            Artifact(
                entry["output"],
                "check",
                storage_file(journal.root, entry["output"]),
                node_id,
                entry["dispatch_id"],
                entry["output_hash"],
            )
            for entry in completed
            if "output_hash" in entry
        ),
        node=node_id,
        dispatch_id=record["dispatch_id"],
        execution_id=rid,
        result=parent["result"],
    )
    return parent


def check_results(journal: RunJournal, rid: str) -> list[CommandResult]:
    with journal.locked():
        return _check_results(journal.read(), rid)


def _check_results(state: State, rid: str) -> list[CommandResult]:
    record = state.get("executions", {}).get(rid)
    require(record is not None and record.get("result"), "Execution is unknown or not finished")
    assert record is not None
    return [
        record["result"],
        *[
            child["result"]
            for child in state["executions"].values()
            if child.get("composite_parent") == rid
        ],
    ]


def command_description(execution: CommandExecution) -> list[str] | str:
    return execution["argv"] or "registered stages: " + ", ".join(execution.get("stages", []))


def _complete_check(
    root: Path,
    rid: str,
    record: ExecutionReceipt,
    observed: StageFacts | None,
    error: str | None,
) -> CommandResult:
    spec = record["spec"]
    execution = spec["execution"]
    code = None
    if observed is None:
        error = error or "Process ended without a recorded exit status"
        after = snapshot(root, record["input_scope"])
    else:
        code = observed["exit_code"]
        scope, before, after = (
            observed["input_scope"],
            observed["files"],
            observed["after_files"],
        )
        record.update({"input_scope": scope, "files": before})
        if "verification" in observed:
            record["verification"] = observed["verification"]
        if selection := observed.get("selection"):
            record["selection"] = selection
        outputs = execution.get("outputs", [])
        if any(before[path] != after[path] for path in scope if path not in outputs):
            error = "Files changed during check"
        if outputs:
            record["output_before"] = {path: before[path] for path in outputs}
            record["output_after"] = {path: after[path] for path in outputs}
        error = error or observed["error"]
        if code is not None and requires_selection(spec, passed=code == 0):
            error = error or selection_error(
                spec,
                record.get("selection"),
                before,
                record.get("verification", []),
                composite_stage="composite_parent" in record and code == 0,
            )
    if mode := execution.get("mode"):
        record["mode"] = mode
    if after != snapshot(root, record["input_scope"]):
        error = error or "Command output snapshot is stale"
    output = storage_file(root, record["output"])
    record.pop("output_hash", None)
    output_hash = transport_evidence.file_hash(output) if output.is_file() else None
    if "engine_grant" in record and observed is not None:
        if output_hash is None or output_hash != observed.get("output_hash"):
            error = error or "Command output missing or changed before reconciliation"
            output_hash = None
        elif not error and is_filtered_make(execution) and not filtered_report_current(output):
            error = "Filtered Make report missing or changed"
    if output_hash is not None:
        record["output_hash"] = output_hash
    status: Literal["BLOCKED", "PASS", "FAIL"] = (
        "BLOCKED" if error else "PASS" if code == 0 else "FAIL"
    )
    result: CommandResult = {
        "id": spec["id"],
        "category": spec["category"],
        "criteria": spec["criteria"],
        "method": spec["method"],
        "kind": spec["kind"],
        "execution": execution,
        "command": command_description(execution),
        "cwd": execution["cwd"],
        "exit_code": code,
        "result": status,
        "evidence": record["output"],
        "execution_id": rid,
    }
    if observed is not None and "reported_runtime" in observed:
        result["reported_runtime"] = observed["reported_runtime"]
    record.update(
        {
            "status": status,
            "ended_at": time.time(),
            "error": error,
            "after_files": after,
            "result": result,
        }
    )
    return result
