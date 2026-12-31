"""One authorized node-state transition per durable ledger command."""

from __future__ import annotations

from typing import Literal

from factory.runtime.contracts import Dispatch, DispatchStatus
from factory.runtime.workflow_core import Invalid

type Action = Literal[
    "claim",
    "start_verification",
    "bind",
    "lost",
    "recover_reserved",
    "recover_running",
    "recover_blocked",
    "pass",
    "fail",
    "accept",
    "invalidate",
]


# Domain-specific evidence, budgets and ownership are checked inside the caller's transaction.
ROUTES: dict[Action, tuple[tuple[DispatchStatus, ...], DispatchStatus]] = {
    "claim": (("pending",), "reserved"),
    "start_verification": (("pending",), "running"),
    "accept": (("pending",), "done"),
    "bind": (("reserved",), "running"),
    "lost": (("reserved", "running", "unknown"), "unknown"),
    "recover_reserved": (("unknown",), "reserved"),
    "recover_running": (("unknown",), "running"),
    "recover_blocked": (("unknown",), "blocked"),
    "pass": (("running",), "done"),
    "fail": (("running",), "blocked"),
    "invalidate": (("pending", "blocked", "unknown", "done"), "pending"),
}


def advance(dispatch: Dispatch, action: Action) -> DispatchStatus:
    route = ROUTES.get(action)
    if route is None or dispatch["status"] not in route[0]:
        raise Invalid(f"Cannot {action} a {dispatch['status']} dispatch")
    return route[1]


def invalidate(dispatch: Dispatch) -> Dispatch:
    return {"status": advance(dispatch, "invalidate"), "attempt": dispatch["attempt"]}
