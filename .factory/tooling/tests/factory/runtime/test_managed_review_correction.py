from typing import cast

import pytest

from factory.runtime.contracts import Finding, Report, State
from factory.runtime.implement_runtime import _failure_identity
from factory.runtime.workflow_core import Invalid


def _report(findings: list[Finding]) -> Report:
    return cast(
        Report,
        {
            "source_hash": "source",
            "files": {"file": "hash"},
            "stage_result": "NEEDS_WORK",
            "checks": [],
            "task_id": "first",
            "findings": findings,
        },
    )


@pytest.mark.level("unit")
def test_failure_identity_resolves_sparse_findings_for_current_and_retained_reports() -> None:
    state = cast(
        State,
        {
            "review_findings": {
                "first": {"REV-5": {"blocking": True}, "REV-6": {"blocking": False}},
                "second": {"REV-5": {"blocking": False}},
            }
        },
    )
    sparse = _report(
        [
            {"id": "REV-5", "status": "open"},
            {"id": "REV-6", "status": "open"},
            {"id": "REV-5", "task_id": "second", "status": "open"},
            {"id": "REV-9", "status": "fixed"},
        ]
    )
    explicit = _report([{"id": "REV-5", "status": "open", "blocking": True}])
    empty = _report([])

    assert _failure_identity(sparse, state) == _failure_identity(explicit, state)
    assert _failure_identity(sparse, state) != _failure_identity(empty, state)
    assert _failure_identity(_report([{"id": "REV-9", "status": "fixed"}]), state) == (
        _failure_identity(empty, state)
    )


@pytest.mark.level("unit")
def test_failure_identity_qualifies_repeated_ids_by_task() -> None:
    state = cast(
        State,
        {
            "review_findings": {
                "first": {"REV-5": {"blocking": True}},
                "second": {"REV-5": {"blocking": True}},
            }
        },
    )
    first = _report([{"id": "REV-5", "status": "open"}])
    second = _report([{"id": "REV-5", "task_id": "second", "status": "open"}])
    assert _failure_identity(first, state) != _failure_identity(second, state)


@pytest.mark.level("unit")
def test_failure_identity_does_not_infer_missing_severity() -> None:
    with pytest.raises(Invalid, match="Missing registered review finding identity"):
        _failure_identity(_report([{"id": "REV-5", "status": "open"}]), cast(State, {}))


@pytest.mark.level("unit")
def test_historical_open_finding_uses_its_report_status() -> None:
    state = cast(
        State,
        {"review_findings": {"first": {"REV-5": {"blocking": True, "status": "fixed"}}}},
    )
    historical = _report([{"id": "REV-5", "status": "open"}])
    explicit = _report([{"id": "REV-5", "status": "open", "blocking": True}])
    assert _failure_identity(historical, state) == _failure_identity(explicit, state)
    assert _failure_identity(historical, state) != _failure_identity(_report([]), state)
