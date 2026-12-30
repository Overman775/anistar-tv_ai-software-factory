"""Check wait interval accounting without a registry."""

import pytest

from factory.isolated_runs.contracts import WaitSpan
from factory.isolated_runs.scheduler import wait_totals


@pytest.mark.level("unit")
def test_wait_totals_union_overlapping_workers_and_preserve_missing_values() -> None:
    measurements = wait_totals(
        (
            WaitSpan(reason="worker_pool", began_at=3.0, ended_at=8.0),
            WaitSpan(reason="worker_pool", began_at=6.0, ended_at=11.0),
            WaitSpan(reason="worker_pool", began_at=12.0),
            WaitSpan(reason="connectivity", began_at=17.0),
            WaitSpan(reason="owner", began_at=24.0, ended_at=24.0),
        )
    )
    assert measurements["worker_pool"] == {"measured_seconds": 8.0, "incomplete": 1}
    assert measurements["connectivity"] == {"measured_seconds": None, "incomplete": 1}
    assert measurements["owner"] == {"measured_seconds": 0.0, "incomplete": 0}
