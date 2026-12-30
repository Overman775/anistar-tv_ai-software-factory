"""Transitions local to a single workflow dispatch."""

from factory.runtime.contracts import Dispatch, Node, RepairIntent, State
from factory.runtime.scheduling.attempt_graph import Action, advance, invalidate
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.workflow_core import Invalid, require


def check_identity(dispatch: Dispatch, expected: str | None) -> None:
    require(
        expected is None or dispatch.get("dispatch_id") == expected, "Assignment dispatch is stale"
    )


def mark_unknown(dispatch: Dispatch, reason: str) -> None:
    require(dispatch["status"] in {"reserved", "running"}, "Not an in-flight request")
    dispatch.update({"status": advance(dispatch, "lost"), "reason": reason})


def reconcile(dispatch: Dispatch, status: str, evidence: str) -> None:
    require(
        dispatch["status"] == "unknown" and isinstance(evidence, str) and evidence.strip(),
        "Reconcile unknown work with actual runtime/file evidence",
    )
    if status not in ("reserved", "running", "blocked"):
        raise Invalid("Invalid reconciliation state")
    if status == "running":
        require(dispatch.get("handle"), "Bind actual handle before claiming running")
    if status == "reserved":
        require(
            not dispatch.get("prompt_submitted") and not dispatch.get("handle"),
            "Cannot redispatch an already sent assignment",
        )
    recovery: dict[str, Action] = {
        "reserved": "recover_reserved",
        "running": "recover_running",
        "blocked": "recover_blocked",
    }
    dispatch["status"] = advance(dispatch, recovery[status])


def repair_reservation(state: State, node: Node) -> RepairIntent | None:
    """Authorize an intent without writing. The reservation event records the debit."""
    intent = state["nodes"][node["id"]].get("repair")
    if intent is not None:
        require(intent["task_id"] == node["task"], "Repair intent belongs to another task")
        RepairBudget(state, node["task"]).require_assignment(intent)
    return intent


def invalidate_for_revision(attempt: Dispatch, *, rejected: bool) -> Dispatch:
    """A graph edit can neither authorize a rejected writer nor drop a selected repair."""
    if (attempt["status"] == "done" and rejected) or (
        attempt["status"] == "pending" and "repair" in attempt
    ):
        return attempt
    return invalidate(attempt)
