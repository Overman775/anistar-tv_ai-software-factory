"""An observed terminal result takes precedence over starting a new live file."""

import asyncio
import time
from collections.abc import AsyncIterator
from concurrent.futures import wait
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite.isolated_run_registry import ArtifactCheckpoint
from factory.isolated_runs.contracts import JournalStatus, Result
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.host import Host, _binding_key, _LiveRun, _LiveWork
from factory.isolated_runs.observation_sessions import ObservationSessions, RecordExecution
from factory.isolated_runs.observation_stream import ObservationRequest, View, ViewFrame
from factory.isolated_runs.observation_transport import ObservationRetirementUnknown
from factory.isolated_runs.opensandbox_contracts import SandboxResource
from factory.isolated_runs.receiver_records import ObservationView, StartReceipt
from tests.factory.isolated_runs.test_installed_profiles import _run

pytestmark = pytest.mark.level("integration")


@pytest.mark.parametrize(
    "cut", ["pending", "checkpoint", "in-flight-proved", "in-flight-unknown", "occupied", "stale"]
)
def test_terminal_view_with_live_backlog(tmp_path: Path, cut: str) -> None:
    host = Host(tmp_path)
    run = (
        _run(True)
        .transition("admitted", reserved=True, resource_id="a" * 64, original_head=None)
        .transition("ready", prepared_at=1.0)
        .transition("started", started_at=2.0, start_attempt_id="b" * 32, start_confirmed=True)
    )
    host.registry.submit(run.request, run.config_path, lambda: run)
    project = host.registry.project_id()
    assert (
        project and run.resource_id and run.image and run.start_attempt_id and run.sandbox_approval
    )
    source = FactSource(
        address=RunAddress(factory_id=project, run_id=run.id),
        resource_id=run.resource_id,
        start_attempt_id=run.start_attempt_id,
        generation=run.sandbox_approval.runtime_sha256,
    )
    resource = SandboxResource(run.resource_id, run.id, run.image)
    environment = MagicMock(spec=Environment, run=run, managed=True)
    environment.fact_source.return_value = source
    terminal = ObservationView(
        run_id=run.id,
        process="exited",
        journal="fixture",
        journal_status=JournalStatus(revision=1, status="completed", nodes={}, answers={}),
        result=Result(outcome="completed", reason="fixture sealed"),
        worker_scope=WorkerScope(
            address=source.address, resource_id=resource.id, start_attempt_id=run.start_attempt_id
        ),
        start_receipt=StartReceipt(
            run_id=run.id, resource_id=resource.id, start_attempt_id=run.start_attempt_id
        ),
    )
    recorded, release, pending, started = Event(), Event(), Event(), Event()
    fenced = cut in {"occupied", "stale"}

    class Reader:
        seq = 0

        async def receive(self) -> ViewFrame:
            if self.seq == (2 if fenced else 1):
                await asyncio.Event().wait()
            assert await asyncio.to_thread(release.wait, 2)
            release.clear()
            self.seq += 1
            # _pull queues the frame before yielding the event loop to this callback.
            asyncio.get_running_loop().call_soon(pending.set)
            return ViewFrame(
                kind="view", seq=self.seq, payload=View(control=terminal, artifact_head=1)
            )

    @asynccontextmanager
    async def opener(
        _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
    ) -> AsyncIterator[Reader]:
        await record_execution("fixture-observer")
        recorded.set()
        yield Reader()

    def publish() -> None:
        pending.clear()
        release.set()
        assert pending.wait(2)

    checkpoint = host.registry.artifact_checkpoint

    def preflight(binding: FactSource) -> ArtifactCheckpoint:
        result = checkpoint(binding)
        if cut == "checkpoint":
            publish()
        return result

    in_flight = cut.startswith("in-flight")
    unknown = cut == "in-flight-unknown"

    async def collect(*_args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if unknown:
                raise ObservationRetirementUnknown() from None
            raise

    with (
        pytest.raises(ObservationRetirementUnknown) if unknown else nullcontext(),
        ObservationSessions(opener, host.registry) as sessions,
        patch.object(host.registry, "artifact_checkpoint", side_effect=preflight) as checked,
        patch.object(host, "_collect_live_file", side_effect=collect) as transfer,
    ):
        idle = MagicMock()
        idle.occupied.return_value = False
        state = _LiveRun(_binding_key(run), artifact_head=1, reconcile_at=2, verified_until=2)
        live = _LiveWork(sessions, idle, idle, idle, idle, {run.id: state})

        def turn() -> None:
            host._receive_live(live, state, run, environment, resource, 1)

        turn()
        session = state.session
        assert session is not None and recorded.wait(2)
        assert session.reservation.no_transfer_authorized
        if in_flight:
            turn()
            assert started.wait(2)
        if cut != "checkpoint":
            publish()
        if fenced:
            idle.occupied.return_value = cut == "occupied"
            if cut == "stale":
                state.view_after = time.monotonic()
            turn()
            assert session._pending is None
            idle.occupied.return_value = False
            turn()  # No new View or End yet. The terminal signal must still block files.
            assert host.registry.get(run.id).result is None
            assert session.reservation.no_transfer_authorized
            publish()
        turn()
        assert checked.call_count == (0 if cut == "pending" or fenced else 1)
        assert transfer.call_count == int(in_flight)
        assert session.reservation.no_transfer_authorized is not in_flight
        final = host.registry.get(run.id)
        assert final.operation == "archive" and final.result == terminal.result
        host._sync_live_run(live, run.id, final)
        assert state.closing
        assert not wait(session.futures(), timeout=2).not_done
        host._reap_live_run(live, run.id, state, final)
    after = host.registry.get(run.id)
    if unknown:
        assert after.observer_pending == session.reservation
        assert after.wait_reason == "manual"
        assert after.reason == "Previous observation execution retirement is unknown"
    else:
        assert after.observer_pending is None
