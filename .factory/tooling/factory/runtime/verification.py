"""Trusted scheduler boundary for one registered Implement command."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from factory.runtime.contracts import CommandResult, ExecutionReceipt, Node, PendingCheck, State
from factory.runtime.workflow_core import graph_identity, require

if TYPE_CHECKING:
    from factory.runtime.run_journal import RunJournal


@dataclass(frozen=True)
class VerificationOperation:
    run_id: str
    node_id: str
    dispatch_id: str
    check_id: str
    grant: str


def prepare(journal: RunJournal, node_id: str, check_id: str) -> VerificationOperation:
    from factory.runtime.transitions.checks import prepare_verification

    return prepare_verification(journal, node_id, check_id)


def execute(journal: RunJournal, operation: VerificationOperation) -> CommandResult | PendingCheck:
    from factory.runtime.transitions.checks import execute_verification

    return execute_verification(journal, operation)


def require_attempt(state: State, node: Node, *, allow_paused: bool = False) -> None:
    current = state["nodes"][node["id"]]
    require(
        state["status"] == "active" and (allow_paused or not state.get("pause_reason")),
        "Run is not available for engine verification",
    )
    require(
        node["stage"] == "verify"
        and not node.get("owns")
        and "project-checks" in node.get("resources", [])
        and current["status"] == "running"
        and bool(current.get("dispatch_id"))
        and not any(field in current for field in ("role", "handle", "assignment", "prompt")),
        "Verification requires a scheduler-owned running attempt with project-checks",
    )
    require(
        all(state["nodes"][key]["status"] == "done" for key in node.get("depends_on", [])),
        "Verification prerequisites are incomplete",
    )
    require(
        not any(
            (other.get("owns") or "project-checks" in other.get("resources", []))
            and state["nodes"][other["id"]]["status"] in {"reserved", "running", "unknown"}
            for other in state["graph"]["nodes"]
            if other["id"] != node["id"]
        ),
        "Another assignment owns the project check resource or can change inputs",
    )


def grant_for(state: State, node: Node, record: ExecutionReceipt) -> str:
    task = state["graph"]["tasks"][node["task"]]
    approval = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "approval_resumed" and event.get("node") == node["id"]
        ),
        None,
    )
    return graph_identity(
        [
            state["run_id"],
            node,
            state["nodes"][node["id"]]["attempt"],
            record["dispatch_id"],
            state["graph"]["sources"][task["source"]],
            state["config"]["_files"],
            approval,
            task["scope"],
            record["request_id"],
            record["output"],
            record["spec"],
            record.get("composite_stages", []),
            record["input_scope"],
            record["files"],
            record["environment"],
        ]
    )


def require_current(
    journal: RunJournal,
    state: State,
    node: Node,
    record: ExecutionReceipt,
    *,
    allow_paused: bool = False,
) -> None:
    from factory.runtime.commands.conditions import environment_current
    from factory.runtime.reports.finish_requirements import for_node
    from factory.runtime.workflow_config import check_config
    from factory.runtime.workflow_core import snapshot

    require_attempt(state, node, allow_paused=allow_paused)
    check_config(state)
    task = state["graph"]["tasks"][node["task"]]
    journal.check_sources(state, task)
    source = state["graph"]["sources"][task["source"]]
    require(
        record["run_id"] == state["run_id"]
        and record["node_id"] == node["id"]
        and record["dispatch_id"] == state["nodes"][node["id"]]["dispatch_id"]
        and record["source_hash"] == source["hash"]
        and record.get("engine_grant") == grant_for(state, node, record)
        and record["spec"] in for_node(state, node, engine=True)["allowed_checks"],
        "Verification execution grant or source is stale",
    )
    require(
        snapshot(journal.root, record["input_scope"]) == record["files"],
        "Verification inputs changed since reservation",
    )
    require(
        environment_current(journal.root, record, state["config"]["_project"]["data"]),
        "Verification environment changed",
    )
