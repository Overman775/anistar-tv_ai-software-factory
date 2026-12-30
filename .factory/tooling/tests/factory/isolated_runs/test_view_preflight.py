"""Only a timed Control open can classify a recovery timeout as a stale view."""

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from factory.database.sqlite import workflow_db
from factory.database.sqlite.isolated_run_registry import Registry, ViewPreflightTimeout
from factory.database.sqlite.layout import RecoveryReadTimeout, preflight_recovery
from factory.isolated_runs.contracts import Request, Run
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.host import Host, _binding_key, _LiveRun, _LiveWork
from factory.isolated_runs.observation_sessions import ObservationSessions, RecordExecution
from factory.isolated_runs.observation_stream import ObservationRequest, View, ViewFrame
from factory.isolated_runs.receiver_records import ObservationView
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import Invalid, digest

pytestmark = pytest.mark.level("integration")


def test_view_preflight_timeout_does_not_enter_or_retry_the_write(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    identity = registry.project_id(create=True)
    with (
        patch.object(
            workflow_db, "preflight_recovery", side_effect=RecoveryReadTimeout("expired")
        ) as preflight,
        pytest.raises(ViewPreflightTimeout, match="preflight timed out"),
        registry._timed_database(lambda: 0.025),
    ):
        pytest.fail("An unverified view entered its write")
    preflight.assert_called_once()
    assert preflight.call_args.args[-1] == 0.025
    assert Registry(tmp_path).project_id() == identity


def test_untimed_open_and_corrupt_schema_are_not_stale(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    registry.project_id(create=True)
    with (
        patch.object(workflow_db, "preflight_recovery", side_effect=RecoveryReadTimeout("expired")),
        pytest.raises(Invalid) as error,
        registry._timed_database(None),
    ):
        pytest.fail("Untimed preflight timeout ignored")
    assert type(error.value) is Invalid
    assert isinstance(error.value.__cause__, RecoveryReadTimeout)
    with workflow_db.database(tmp_path, control=True) as db:
        db.execute("CREATE TABLE incompatible (id INTEGER)")
    with (
        pytest.raises(Invalid, match="Unsupported workflow database") as error,
        registry._timed_database(lambda: 1.0),
    ):
        pytest.fail("Incompatible layout accepted")
    assert type(error.value) is Invalid
    assert isinstance(error.value.__cause__, sqlite3.DatabaseError)


def test_failure_inside_timed_write_remains_invalid_and_rolls_back(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    identity = registry.project_id(create=True)
    assert identity is not None
    with pytest.raises(Invalid) as error, registry._timed_database(lambda: 1.0) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM isolated_project")
        raise RecoveryReadTimeout("different operation inside write")
    assert type(error.value) is Invalid
    assert isinstance(error.value.__cause__, RecoveryReadTimeout)
    assert Registry(tmp_path).project_id() == identity


@pytest.mark.parametrize("cut", ["view", "deferred", "failure-handler"])
def test_host_charges_preflight_failure_once_per_retired_view(tmp_path: Path, cut: str) -> None:
    host = Host(tmp_path)
    definition = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text(encoding="utf-8")
    run = (
        Run(
            id="run-000000000001",
            request=Request(key="view", task="view"),
            definition=definition,
            definition_sha256=digest(definition.encode()),
            config_path=".factory/factory.yaml",
            mode="worktree",
            stage="queued",
            created_at=1.0,
        )
        .transition("admitted", reserved=True, resource_id=str(tmp_path))
        .transition("ready", prepared_at=1.0)
        .transition("started", started_at=2.0)
    )
    host.registry.submit(run.request, run.config_path, lambda: run)
    environment = Environment(tmp_path, run)
    source = environment.fact_source(tmp_path)
    starts: list[int] = []
    failures: list[float] = []

    class Reader:
        sent = False

        async def receive(self) -> ViewFrame:
            if self.sent:
                await asyncio.Event().wait()
            self.sent = True
            return ViewFrame(
                seq=1,
                kind="view",
                payload=View(
                    control=ObservationView(run_id=run.id, process="alive"), artifact_head=0
                ),
            )

    @asynccontextmanager
    async def open_reader(
        _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
    ) -> AsyncIterator[Reader]:
        starts.append(request.next_fact)
        yield Reader()

    state = _LiveRun(_binding_key(run), route=(environment, tmp_path))
    failed_effect = MagicMock(side_effect=OSError("lost reply"))
    # The handler checkpoints before the effect and again before writing the hold.
    allowed_writes = 2 if cut == "failure-handler" else 0

    def timeout_view(
        path: Path, schema: str, name: str, timeout: float, *, header_timeout: float | None = None
    ) -> None:
        nonlocal allowed_writes
        assert header_timeout is None
        if timeout > 0.05 or allowed_writes:
            if timeout <= 0.05:
                allowed_writes -= 1
            preflight_recovery(path, schema, name, timeout)
            return
        failures.append(timeout)
        if len(failures) == 2:
            # The reader may reach EOF while its last view is being applied.
            assert state.session is not None
            state.session._record_outcome("eof")
        raise RecoveryReadTimeout("view write")

    lane = MagicMock()
    lane.take.return_value = None
    lane.start.return_value = False
    lane.occupied.return_value = False
    with (
        ObservationSessions(open_reader, host.registry) as sessions,
        patch.object(workflow_db, "preflight_recovery", side_effect=timeout_view),
        patch.object(host, "reconcile_view") as effects,
    ):
        live = _LiveWork(sessions, lane, lane, lane, lane)
        for attempt in (1, 2):
            state.verified_until = state.reconcile_at = time.monotonic() + 3
            host._observation_turn(live, state, run, 0, time.monotonic())
            assert state.session is not None
            deadline = time.monotonic() + 2
            if cut == "deferred" or (cut == "failure-handler" and attempt == 1):
                while len(starts) < attempt:
                    assert time.monotonic() < deadline
                    time.sleep(0.005)
                effect = failed_effect if cut == "failure-handler" else effects
                host._run_live_effect(run, state.session, time.monotonic(), effect)
            while state.session is not None:
                host._observation_turn(live, state, run, 0, time.monotonic())
                assert time.monotonic() < deadline
                time.sleep(0.005)
            assert state.interruptions == attempt
            assert state.held == (attempt == 2)
            assert host.registry.get(run.id).observer_pending is None
        state.verified_until = state.reconcile_at = time.monotonic() + 3
        host._observation_turn(live, state, run, 0, time.monotonic())
        assert state.session is None
        effects.assert_not_called()
        assert failed_effect.call_count == int(cut == "failure-handler")
    current = Registry(tmp_path).get(run.id)
    assert (current.wait_reason, current.reason) == ("manual", "observation-interrupted")
    assert starts == [0, 0] and failures == [0.05, 0.05]
    assert host.registry.fact_checkpoint(source).next_fact == 0
