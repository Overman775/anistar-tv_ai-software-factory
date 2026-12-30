"""Bounded retrospective facts from the authorized workflow, including successful work."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from factory.processes.retro_sources import worker_material, workflow_material
from factory.runtime.observability.export_feed import CheckObservation, RunEvent, RunObservation
from factory.runtime.retro.models import RetroAssignment, RetroObservation, RetroReport


def _source(
    events: list[dict[str, Any]], checks: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    db = Mock()
    db.history.archived_state.return_value = {
        "run_id": "run",
        "status": "completed",
        "workspace": "/fixture",
        "config": {
            "_path": "/fixture/factory.yaml",
            "_files": {},
            "_project": {"data": {"id": "p"}},
        },
        "graph": {"tasks": {}},
        "events": events,
        "executions": checks or {},
    }
    db.observations.read_run.return_value = []
    with patch("factory.isolated_runs.history.retro_summary", return_value=None):
        material = workflow_material(Path("/fixture"), "run", db)
    result = worker_material(material)
    assert not db.packets.mock_calls and not db.history.stored_evidence.called
    if worst := result["facts"]["packet_delivery"]["slowest"]:
        assignment = RetroAssignment(
            dispatch="worker", variant="v", mode="analysis-only", sources=(material.source,)
        )
        for ref in worst["refs"].values():
            observation = RetroObservation(
                source_id="run",
                episode="a",
                evidence=ref,
                process="implement",
                operation="read",
                condition="large packet",
                symptom="delay",
                rationale="timed in journal",
                outcome="success",
            )
            assignment.validate_report(
                RetroReport(
                    dispatch="worker",
                    variant="v",
                    mode="analysis-only",
                    summary="Measured episode",
                    observations=(observation,),
                )
            )
    return result


@pytest.mark.level("unit")
def test_delivery_is_scoped_citable_and_counted_once_without_waiting_for_finish() -> None:
    a = {"node": "write", "dispatch_id": "a", "handle": "private-session"}
    b = dict(a, dispatch_id="b")
    v = {"bytes": 200, "delivery_bytes": 150, "chunks": 3, "retained_instruction_bytes": 50}
    events = [
        dict(node="write", dispatch_id="a", event="packet_prepared", at=0),
        dict(a, event="bound", at=1),
        dict(a, event="packet_confirmed", at=7),
        dict(a, event="finished", at=9, outcome="PASS"),
        dict(b, event="bound", at=10),
        dict(node="write", dispatch_id="b", event="packet_prepared", at=12),
        dict(b, event="packet_confirmed", at=23, delivery=v),
    ]
    source = _source(events + [events[4], events[-1]])
    timing = source["facts"]["packet_delivery"]
    assert timing["prepare_to_confirm"] == {"seconds": 18, "measured": 2, "eligible": 2}
    assert timing["bind_to_confirm"] == {"seconds": 19, "measured": 2, "eligible": 2}
    assert timing["first_handle"]["seconds"] == 6
    assert timing["repeat_handle"]["seconds"] == 13
    assert timing["volume"] == dict(v, measured=1, eligible=2)
    assert timing["slowest"]["dispatch"] == "b"
    assert timing["slowest"]["first_handle"] is False
    assert timing["slowest"]["volume"] == v
    assert "confirm_to_finish_seconds" not in timing["slowest"]
    assert timing["slowest"]["refs"] == {
        "prepared": "run/events/5",
        "bound": "run/events/4",
        "confirmed": "run/events/6",
    }
    assert "private-session" not in json.dumps(source)
    assert source == _source(events)
    successful = _source(events[:4])["facts"]["packet_delivery"]["slowest"]
    assert successful["outcome"] == "PASS" and successful["refs"]["finished"] == "run/events/3"
    assert successful["first_handle"] is True and successful["confirm_to_finish_seconds"] == 2


@pytest.mark.level("unit")
def test_missing_reversed_or_unrelated_pairs_do_not_mean_zero_seconds() -> None:
    a = {"node": "write", "dispatch_id": "a", "handle": "one"}
    legacy = _source([dict(a, event="bound", at=0), dict(a, event="prompt_prepared", at=1)])
    empty = legacy["facts"]["packet_delivery"]
    assert empty["bind_to_confirm"] == {"seconds": None, "measured": 0, "eligible": 0}
    assert empty["volume"]["bytes"] is None and empty["slowest"] is None
    facts = _source(
        [
            dict(a, event="bound", at=1),
            dict(node="write", dispatch_id="a", event="packet_prepared", at=3),
            dict(a, event="packet_confirmed", at=2, handle="other"),
            dict(a, event="packet_prepared", at=4, dispatch_id="b"),
            dict(a, event="bound", at=5, dispatch_id="c"),
            dict(a, event="packet_confirmed", at=5, dispatch_id="c"),
        ]
    )["facts"]["packet_delivery"]
    assert facts["prepare_to_confirm"] == {"seconds": None, "measured": 0, "eligible": 3}
    assert facts["bind_to_confirm"] == {"seconds": 0, "measured": 1, "eligible": 3}
    assert set(facts["slowest"]["refs"]) == {"bound", "confirmed"}


@pytest.mark.level("unit")
def test_conflicting_endpoints_and_uncertain_times_leave_gaps() -> None:
    a = {"node": "write", "dispatch_id": "a", "handle": "one"}
    b = dict(a, dispatch_id="b")
    c = dict(a, dispatch_id="c")
    d = dict(a, dispatch_id="d")
    facts = _source(
        [
            dict(a, event="bound", at=1),
            dict(a, event="packet_confirmed", at=5),
            dict(a, event="packet_confirmed", at=6),
            dict(b, event="bound", at=7),
            dict(b, event="packet_confirmed", at=float("nan")),
            dict(c, event="bound", at=8),
            dict(c, event="packet_confirmed", at=11, node="review"),
            dict(d, event="bound"),
            dict(d, event="packet_confirmed", at=12),
        ]
    )["facts"]["packet_delivery"]
    assert facts["bind_to_confirm"] == {"seconds": None, "measured": 0, "eligible": 4}
    assert facts["slowest"] is None
    assert facts["volume"]["measured"] == 0


@pytest.mark.level("unit")
def test_check_peak_uses_all_receipts_and_distinguishes_changed_inputs() -> None:
    spec = {"id": "suite", "method": "command"}
    checks: dict[str, dict[str, Any]] = {
        str(i): dict(
            node_id="verify",
            dispatch_id=str(i),
            spec=spec,
            files={"private.py": str(i)},
            source_hash="same",
            status="PASS",
            started_at=i,
            ended_at=i + 1,
        )
        for i in range(14)
    }
    checks["13"]["ended_at"] = 113
    checks["14"] = dict(checks["0"], node_id="other", ended_at=999)
    checks["15"] = dict(checks["0"], status="running")
    del checks["15"]["ended_at"]
    s = _source([], checks)
    assert len(s["facts"]["checks"]) == 12
    costly = s["facts"]["repeated_check"]
    assert costly["time"] == {"seconds": 113, "measured": 14, "eligible": 15}
    assert costly["same_input_map"] is False
    assert costly["slowest"] == {
        "ref": "run/checks/13",
        "dispatch": "13",
        "seconds": 100,
        "status": "PASS",
    }
    assert costly["slowest"]["ref"] in s["evidence"]
    assert "private.py" not in json.dumps(s)
    for check in checks.values():
        check["files"] = {"private.py": "same"}
    assert _source([], checks)["facts"]["repeated_check"]["same_input_map"] is True
    checks["0"]["files"].clear()
    assert _source([], checks)["facts"]["repeated_check"]["same_input_map"] is None


@pytest.mark.level("unit")
def test_usage_keeps_elapsed_and_summed_work_separate() -> None:
    from factory.processes.improvement_usage import workflow_usage

    def event(kind: str, at: float, dispatch: str | None = None) -> RunEvent:
        return RunEvent(kind, at, None, dispatch, None, None, None, None, None, None, None)

    events = [
        event("created", 0),
        event("reserved", 1, "a"),
        event("reserved", 2, "b"),
        event("finished", 8, "a"),
        event("finished", 9, "b"),
        event("archived", 10),
    ]
    row = CheckObservation("e", "a", "n", "suite", 1, 9, "pass", 0)
    record = RunObservation(
        "run",
        "p",
        "completed",
        None,
        events,
        [],
        set(),
        [],
        [],
        [],
        [row, row, row._replace(execution="f", end=None)],
        {},
    )
    usage = workflow_usage(record)
    assert usage["elapsed"] == {"seconds": 10, "eligible": 1, "measured": 1}
    assert usage["attempt_time"] == {"seconds": 14, "eligible": 2, "measured": 2}
    assert usage["command_time"] == {"seconds": 8, "eligible": 2, "measured": 1}
    assert usage["tokens"] is None and not usage["costs"]
