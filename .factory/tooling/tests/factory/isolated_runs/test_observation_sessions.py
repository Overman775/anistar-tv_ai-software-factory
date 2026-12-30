"""A Control writer must not monopolize the shared observation loop."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.isolated_runs.contracts import ObserverReservation
from factory.isolated_runs.environment import Resource
from factory.isolated_runs.observation_sessions import RecordExecution, Session
from factory.isolated_runs.observation_stream import (
    OBSERVATION_VIEW_STALE_SECONDS,
    ObservationDecoder,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
)
from factory.isolated_runs.receiver_records import ObservationView


def _session(number: int, clock: Callable[[], float] = monotonic) -> Session:
    source = FactSource(
        address=RunAddress(factory_id="fixture", run_id=f"run-{number:012x}"),
        resource_id=f"/worker/{number}",
    )
    permit = ObserverReservation(source=source, nonce=f"{number:032x}")
    return Session(
        permit, Mock(spec=Registry), asyncio.get_running_loop(), clock, notify_frame=Event().set
    )


class _Reader:
    def __init__(self, session: Session) -> None:
        self.offered = asyncio.Event()
        self.frames: list[ObservationFrame] = [
            ReadyFrame(
                seq=0,
                kind="ready",
                payload=Ready(
                    source=session.source, requested_start=0, protocol="factory-observation/1"
                ),
            ),
            ViewFrame(
                seq=1,
                kind="view",
                payload=View(
                    control=ObservationView(run_id=session.source.address.run_id, process="alive"),
                    artifact_head=0,
                ),
            ),
        ]

    async def receive(self) -> ObservationFrame | None:
        frame = self.frames.pop(0) if self.frames else None
        if not isinstance(frame, ReadyFrame):
            self.offered.set()
        return frame


@asynccontextmanager
async def _held_commit(writer: Session) -> AsyncIterator[None]:
    entered, release, expired = Event(), Event(), Event()

    def pause(statement: str) -> None:
        if statement == "COMMIT":
            entered.set()
            if not release.wait(3):
                expired.set()

    def commit() -> None:
        with closing(sqlite3.connect(":memory:")) as db, writer.guard(), db:
            db.set_trace_callback(pause)
            db.execute("BEGIN IMMEDIATE")

    transaction = asyncio.create_task(asyncio.to_thread(commit))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        yield
        assert not expired.is_set(), "The shared loop waited for another session's COMMIT"
    finally:
        release.set()
        await transaction


@pytest.mark.level("integration")
@pytest.mark.parametrize("eof", [False, True])
def test_neighbor_drains_view_while_sqlite_commit_is_held(eof: bool) -> None:
    async def exercise() -> None:
        writer, neighbor = _session(1), _session(2)
        first, second = _Reader(writer), _Reader(neighbor)
        if eof:
            first.frames.clear()
        async with asyncio.TaskGroup() as tasks:
            async with _held_commit(writer):
                blocked = tasks.create_task(writer._pull(first))
                await asyncio.wait_for(first.offered.wait(), 1)
                other = tasks.create_task(neighbor._pull(second))
                await asyncio.wait_for(second.offered.wait(), 1)
                pending = neighbor.take()
                assert pending is not None and isinstance(pending.frame, ViewFrame)
                assert pending.frame.payload.control.run_id == neighbor.source.address.run_id
                await asyncio.wait_for(other, 1)
                assert neighbor.delivery_outcome() == "eof"
                assert not blocked.done(), "The first reader retired before COMMIT"
            if not eof:
                assert writer.take() is not None
            await asyncio.wait_for(blocked, 1)
            with pytest.raises(StaleCheckpoint), writer.guard():
                pytest.fail("An ended reader authorized another write")

    asyncio.run(exercise())


@pytest.mark.level("integration")
def test_cancellation_during_eof_keeps_adapter_until_commit() -> None:
    async def exercise() -> None:
        session = _session(1)
        reader = _Reader(session)
        reader.frames.clear()
        exited = asyncio.Event()
        request = ObservationRequest(source=session.source, next_fact=0, lease_ms=4_000)

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[_Reader]:
            try:
                yield reader
            finally:
                exited.set()

        async with asyncio.TaskGroup() as tasks:
            async with _held_commit(session):
                task = tasks.create_task(session._read(opener, Path("/worker/1"), request))
                await asyncio.wait_for(reader.offered.wait(), 1)
                task.cancel()
                await asyncio.sleep(0)
                assert not exited.is_set(), "Adapter exited during a guarded COMMIT"
                assert session.reader_ending()
                assert not session.active(), "Cancellation retained the clean EOF view allowance"
                with pytest.raises(StaleCheckpoint), session.guard():
                    pytest.fail("Another write overtook the EOF barrier")
                task.cancel()
                await asyncio.sleep(0)
                assert not exited.is_set()
            await asyncio.wait_for(task, 1)
            assert exited.is_set()
            assert session.delivery_outcome() == "interrupted"
            with pytest.raises(StaleCheckpoint), session.guard():
                pytest.fail("Cancelled reader still authorized writes")

    asyncio.run(exercise())


@pytest.mark.level("unit")
@pytest.mark.parametrize("age", [1.0, OBSERVATION_VIEW_STALE_SECONDS])
def test_view_age_includes_time_in_transport(age: float) -> None:
    async def exercise() -> None:
        now = 0.0
        session = _session(1, lambda: now)
        reader = _Reader(session)
        request = ObservationRequest(source=session.source, next_fact=0, lease_ms=4_000)
        chunk = b"".join(map(encode_observation_frame, reader.frames))
        reader.frames = list(ObservationDecoder(request).feed(chunk))
        view = reader.frames[1]
        assert isinstance(view, ViewFrame) and view.received_at is not None
        now = view.received_at + age
        if age >= OBSERVATION_VIEW_STALE_SECONDS:
            with pytest.raises(ObservationError, match="observation-interrupted"):
                await session._pull(reader)
            assert session.take() is None
            return
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(session._pull(reader))
            await reader.offered.wait()
            pending = session.take()
            assert pending is not None and pending.received_at == view.received_at

    asyncio.run(exercise())
