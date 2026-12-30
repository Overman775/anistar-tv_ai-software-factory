"""Compact, dispatch-scoped observations from an already authorized workflow state."""

from collections import defaultdict
from math import isfinite
from typing import Any

from factory.runtime.contracts import ExecutionReceipt, LedgerEvent

type Ticket = tuple[str, str]
type Markers = dict[str, int | None]


def _seconds(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    elapsed = end - start
    return elapsed if isfinite(elapsed) and elapsed >= 0 else None


def _time(samples: list[float | None]) -> dict[str, float | None]:
    measured = [value for value in samples if value is not None]
    return {
        "seconds": round(sum(measured), 3) if measured else None,
        "measured": len(measured),
        "eligible": len(samples),
    }


def _markers(events: list[LedgerEvent]) -> tuple[dict[Ticket, Markers], dict[str, int]]:
    tickets: dict[Ticket, Markers] = defaultdict(dict)
    for index, event in enumerate(events):
        kind = event["event"]
        if kind not in {"bound", "packet_prepared", "packet_confirmed", "finished"}:
            continue
        node, dispatch = event.get("node"), event.get("dispatch_id")
        if not node or not dispatch:
            continue
        marks = tickets[node, dispatch]
        if kind in marks:
            prior = marks[kind]
            if prior is not None and events[prior] != event:
                marks[kind] = None  # Ambiguous endpoint, not another assignment.
            continue
        marks[kind] = index
    first: dict[str, int] = {}
    for marks in tickets.values():
        bound = marks.get("bound")
        if bound is not None and (handle := events[bound].get("handle")):
            first[handle] = min(bound, first.get(handle, bound))
    return tickets, first


def _interval(events: list[LedgerEvent], start: int | None, end: int | None) -> float | None:
    if start is None or end is None or start >= end:
        return None
    if (handle := events[start].get("handle")) and events[end].get("handle") != handle:
        return None
    return _seconds(events[start].get("at"), events[end].get("at"))


def packet_delivery(run: str, events: list[LedgerEvent]) -> dict[str, Any]:
    """Count packet tickets once. Inline and plain ACP prompts lack this handshake."""
    tickets, first = _markers(events)
    prepared: list[float | None] = []
    bound: list[float | None] = []
    initial: list[float | None] = []
    repeated: list[float | None] = []
    confirmations = 0
    volumes = []
    longest = -1.0
    slowest = None
    for (node, dispatch), marks in tickets.items():
        if "packet_prepared" not in marks and "packet_confirmed" not in marks:
            continue
        ready, start, end = (
            marks.get("packet_prepared"),
            marks.get("bound"),
            marks.get("packet_confirmed"),
        )
        prepared.append(_interval(events, ready, end))
        elapsed = _interval(events, start, end)
        bound.append(elapsed)
        confirmations += "packet_confirmed" in marks
        if end is not None and (volume := events[end].get("delivery")) is not None:
            volumes.append(volume)
        if start is None:
            continue
        if handle := events[start].get("handle"):
            (initial if first[handle] == start else repeated).append(elapsed)
        if end is not None and elapsed is not None and elapsed > longest:
            longest = elapsed
            refs = {"bound": f"{run}/events/{start}", "confirmed": f"{run}/events/{end}"}
            if prepared[-1] is not None:
                refs["prepared"] = f"{run}/events/{ready}"
            slowest = {
                "node": node,
                "dispatch": dispatch,
                "seconds": round(elapsed, 3),
                "refs": refs,
            }
            if handle:
                slowest["first_handle"] = first[handle] == start
            if "delivery" in events[end]:
                slowest["volume"] = events[end]["delivery"]
            finish = marks.get("finished")
            if finish is not None and finish > end and (outcome := events[finish].get("outcome")):
                refs["finished"] = f"{run}/events/{finish}"
                slowest["outcome"] = outcome
                remaining = _seconds(events[end].get("at"), events[finish].get("at"))
                slowest["confirm_to_finish_seconds"] = (
                    round(remaining, 3) if remaining is not None else None
                )
    return {
        "prepare_to_confirm": _time(prepared),
        "bind_to_confirm": _time(bound),
        "first_handle": _time(initial),
        "repeat_handle": _time(repeated),
        "volume": {
            "eligible": confirmations,
            "measured": len(volumes),
            "bytes": sum(v["bytes"] for v in volumes) if volumes else None,
            "delivery_bytes": sum(v["delivery_bytes"] for v in volumes) if volumes else None,
            "chunks": sum(v["chunks"] for v in volumes) if volumes else None,
            "retained_instruction_bytes": sum(v["retained_instruction_bytes"] for v in volumes)
            if volumes
            else None,
        },
        "slowest": slowest,
    }


def repeated_check(run: str, executions: dict[str, ExecutionReceipt]) -> dict[str, Any] | None:
    """Largest sum of observed durations for a repeated check on one node."""
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, receipt in executions.items():
        groups[receipt["node_id"], receipt["spec"]["id"]].append(key)
    longest = -1.0
    result: dict[str, Any] | None = None
    for (node, name), keys in groups.items():
        if len(keys) < 2:
            continue
        durations = {
            key: _seconds(executions[key]["started_at"], executions[key].get("ended_at"))
            for key in keys
        }
        measured = {key: d for key, d in durations.items() if d is not None}
        total = sum(measured.values())
        if not measured or total <= longest:
            continue
        longest = total
        peak = max(measured, key=measured.__getitem__)
        result = {
            "node": node,
            "check": name,
            "time": _time(list(durations.values())),
            "slowest": {
                "ref": f"{run}/checks/{peak}",
                "dispatch": executions[peak]["dispatch_id"],
                "status": executions[peak]["status"],
                "seconds": round(measured[peak], 3),
            },
        }
    if result is not None:
        inputs = [executions[key]["files"] for key in groups[result["node"], result["check"]]]
        result["same_input_map"] = all(m == inputs[0] for m in inputs) if all(inputs) else None
    return result
