"""Control-owned lifetimes for live reader and file operations."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, wait
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal, Protocol

from factory.contracts.runs import FactSource
from factory.database.sqlite.isolated_run_registry import (
    Registry,
    StaleCheckpoint,
    ViewPreflightTimeout,
)
from factory.isolated_runs import observation_transport
from factory.isolated_runs.contracts import ObserverReservation
from factory.isolated_runs.environment import Resource, SandboxLost
from factory.isolated_runs.observation_stream import (
    OBSERVATION_VIEW_STALE_SECONDS,
    EndFrame,
    ErrorCode,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
    PageFrame,
    PulseFrame,
    ReadyFrame,
    ViewFrame,
)
from factory.isolated_runs.observation_transport import ObservationRetirementUnknown
from factory.isolated_runs.observation_transport import RecordExecution as RecordExecution
from factory.isolated_runs.observer import (
    local_observer_fd,
    lock_observer_file,
    remove_observer_file,
)
from factory.isolated_runs.opensandbox_contracts import OpenSandboxUnavailable
from factory.isolated_runs.project import run_directory

LIVE_SLOTS = 8
FILE_SLOTS = 2
LEASE_MS = 4_000
IDLE_SECONDS = 2.5
TEARDOWN_SECONDS = 1.0
type Clock = Callable[[], float]
type DeliveryOutcome = Literal["neutral", "eof"] | ErrorCode
_OUTCOME_PRIORITY = {"neutral": 0, "eof": 1, "interrupted": 2}


class ObservationReader(Protocol):
    async def receive(self) -> ObservationFrame | None: ...


class OpenObservation(Protocol):
    def __call__(
        self,
        resource: Resource,
        request: ObservationRequest,
        /,
        *,
        record_execution: RecordExecution,
    ) -> AbstractAsyncContextManager[ObservationReader]: ...


@dataclass(frozen=True)
class PendingFrame:
    frame: PageFrame | ViewFrame
    received_at: float


class Session:
    """A new object is a new fence, even if all durable identities match."""

    def __init__(
        self,
        reservation: ObserverReservation,
        registry: Registry,
        loop: asyncio.AbstractEventLoop,
        clock: Clock,
        *,
        notify_frame: Callable[[], None],
        lifetime_fd: int | None = None,
    ) -> None:
        self.reservation = reservation
        self.source = reservation.source
        self._registry = registry
        self._loop = loop
        self._clock = clock
        self._notify_frame = notify_frame
        self.lifetime_fd = lifetime_fd
        self.local_retirement_reproved = False
        # The shared I/O loop may take the state lock, never wait for a SQLite writer.
        self._lock = Lock()
        self._writes = Lock()
        self._current = True
        self._effects_open = True
        self._file_admission_closed = False
        self._applying_view: float | None = None
        self._pending: PendingFrame | None = None
        self._drained = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None
        self._file_task: asyncio.Task[None] | None = None
        self._reader: Future[None] | None = None
        self._delivery_outcome: DeliveryOutcome = "neutral"
        self._directed_cancellations: set[asyncio.Task[None]] = set()
        self._retirement_proved = False
        self._file: Future[None] | None = None

    @contextmanager
    def _guarded_write(self) -> Iterator[None]:
        with self._writes:
            try:
                yield
            except ViewPreflightTimeout:
                # Charge this delivery before EOF or a deferred effect can retire the reader.
                self._record_outcome("interrupted")
                self._fence_locked(cancel_reader=True)
                raise

    @contextmanager
    def guard(self, *, view_at: float | None = None) -> Iterator[None]:
        """Keep retirement outside the entire SQLite write, including COMMIT."""
        with self._lock:
            self._require_fresh(view_at, allow_clean_eof=False)
        with self._guarded_write():
            with self._lock:
                self._require_fresh(view_at, allow_clean_eof=False)
            yield

    def view_remaining(self, view_at: float) -> float:
        # A failed reader revokes the session even while waiting for a writer to finish.
        return self._remaining(view_at) if self.active() else 0.0

    def _remaining(self, view_at: float) -> float:
        return view_at + OBSERVATION_VIEW_STALE_SECONDS - self._clock()

    def _require_fresh(self, view_at: float | None, *, allow_clean_eof: bool) -> None:
        if (
            not self._current
            or not self._effects_open
            and not allow_clean_eof
            or view_at is not None
            and self._remaining(view_at) <= 0
        ):
            raise StaleCheckpoint("Runtime observation session or view expired")

    @contextmanager
    def applying_view(self, view_at: float) -> Iterator[None]:
        with self._lock:
            self._require_fresh(view_at, allow_clean_eof=False)
            assert self._applying_view is None
            self._applying_view = view_at
        try:
            yield
        finally:
            with self._lock:
                self._applying_view = None

    @contextmanager
    def view_guard(self, view_at: float) -> Iterator[None]:
        with self._guarded_write():
            with self._lock:
                if self._applying_view != view_at:
                    raise StaleCheckpoint("Runtime view is no longer applying")
                self._require_fresh(view_at, allow_clean_eof=True)
            yield

    @property
    def file_admission_closed(self) -> bool:
        with self._lock:
            return not self._current or not self._effects_open or self._file_admission_closed

    def frame_pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    def take(self) -> PendingFrame | None:
        if self._writes.locked():
            return None
        with self._lock:
            pending = self._pending
            self._pending = None
        if pending is not None:
            if self._clock() - pending.received_at >= OBSERVATION_VIEW_STALE_SECONDS:
                self._record_outcome("interrupted")
                self.fence()
                raise ObservationError("interrupted")
            self._loop.call_soon_threadsafe(self._drained.set)
        return pending

    def start(
        self, opener: OpenObservation, resource: Resource, request: ObservationRequest
    ) -> None:
        assert self._reader is None
        self._reader = asyncio.run_coroutine_threadsafe(
            self._read(opener, resource, request), self._loop
        )

    async def _read(
        self, opener: OpenObservation, resource: Resource, request: ObservationRequest
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._reader_task = task
        lifetime = local_observer_fd.set(self.lifetime_fd)
        submitting = False
        try:
            if self._current:
                await asyncio.to_thread(self._registry.check_observer_view, self.reservation)
            if self._current:
                submitting = True
                async with opener(
                    resource, request, record_execution=self._record_execution
                ) as reader:
                    try:
                        await self._pull(reader)
                    except asyncio.CancelledError:
                        # The receive is cancelled. Only a completed adapter exit proves retirement.
                        self.record_failure(ObservationError("cancelled"), task=task)
                        await self._finish_reader()
                    except Exception as exc:
                        if isinstance(exc, ObservationError):
                            self.record_failure(exc, task=task)
                        else:
                            self.record_failure(ObservationRetirementUnknown(), task=task)
                        await self._finish_reader()
                        raise
            self._retirement_proved = True
        except (StaleCheckpoint, asyncio.CancelledError) as exc:
            if submitting and isinstance(exc, asyncio.CancelledError):
                self.record_failure(ObservationRetirementUnknown(), task=task)
            await self._finish_reader()
            if submitting:
                raise ObservationRetirementUnknown() from None
            self._retirement_proved = True
        except ObservationError as exc:
            self.record_failure(exc, task=task)
            await self._finish_reader()
            self._retirement_proved = not isinstance(exc, ObservationRetirementUnknown)
            raise
        except Exception:
            self.record_failure(ObservationRetirementUnknown(), task=task)
            await self._finish_reader()
            if submitting:
                raise ObservationRetirementUnknown() from None
            self._retirement_proved = True
            raise ObservationError("interrupted") from None
        finally:
            self._directed_cancellations.discard(task)
            self._reader_task = None
            local_observer_fd.reset(lifetime)

    def _wait_for_writes(self) -> None:
        with self._writes:
            pass

    def _close_effects(self, *, clean: bool) -> None:
        with self._lock:
            self._effects_open = False
            if not clean:
                self._current = False
                self._pending = None

    async def _finish_reader(self, *, clean: bool = False) -> None:
        """Deny new writes immediately. Keep the adapter until an active COMMIT ends."""
        self._close_effects(clean=clean)
        self._cancel_task(self._file_task)
        if self._writes.locked():
            barrier = asyncio.create_task(asyncio.to_thread(self._wait_for_writes))
            cancelled = False
            while not barrier.done():
                try:
                    await asyncio.shield(barrier)
                except asyncio.CancelledError:
                    self._close_effects(clean=False)
                    cancelled = True
            barrier.result()
            if cancelled:
                raise asyncio.CancelledError

    async def _pull(self, reader: ObservationReader) -> None:
        delay = observation_transport.OPEN_SECONDS + observation_transport.FIRST_FRAME_SECONDS
        while True:
            deadline = asyncio.timeout(delay)
            try:
                async with deadline:
                    frame = await reader.receive()
            except TimeoutError:
                if deadline.expired():
                    raise ObservationError("interrupted") from None
                raise
            if frame is None:
                self._record_outcome("eof")
                await self._finish_reader(clean=True)
                return
            delay = IDLE_SECONDS
            if isinstance(frame, EndFrame):
                # Stop new transfers, but keep reading for EOF and transport exit proof.
                with self._lock:
                    self._file_admission_closed = True
                continue
            if isinstance(frame, (ReadyFrame, PulseFrame)):
                continue
            ingress = frame.received_at if isinstance(frame, ViewFrame) else None
            received_at = self._clock() if ingress is None else ingress
            remaining = self._remaining(received_at)
            if remaining <= 0:
                raise ObservationError("interrupted")
            self._drained.clear()
            with self._lock:
                if not self._current:
                    break
                assert self._pending is None
                if isinstance(frame, ViewFrame) and frame.payload.control.result is not None:
                    # A command can fence the View's effects, but draining it cannot reopen files.
                    self._file_admission_closed = True
                self._pending = PendingFrame(frame, received_at)
            self._notify_frame()
            try:
                async with asyncio.timeout(remaining):
                    await self._drained.wait()
            except TimeoutError:
                raise ObservationError("interrupted") from None
        await self._finish_reader()

    async def _record_execution(
        self, execution_id: str, *, docker_command_sha256: str | None = None
    ) -> None:
        def record() -> None:
            with self._writes:
                self.reservation = self._registry.record_observer_execution(
                    self.reservation, execution_id, docker_command_sha256=docker_command_sha256
                )

        await asyncio.to_thread(record)

    @property
    def file_running(self) -> bool:
        return self._file is not None and not self._file.done()

    def start_file(self, transfer: Callable[[], Awaitable[None]]) -> None:
        assert not self.file_running
        if self.reservation.no_transfer_authorized:
            self.reservation = self._registry.authorize_observer_transfer(self.reservation)
        self._file = asyncio.run_coroutine_threadsafe(self._transfer(transfer), self._loop)

    async def _transfer(self, transfer: Callable[[], Awaitable[None]]) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._file_task = task
        lifetime = local_observer_fd.set(self.lifetime_fd)
        try:
            if not self.file_admission_closed:
                with observation_transport.file_cancellation.set(
                    observation_transport.FileCancellation(task)
                ):
                    await transfer()
        except ObservationError as exc:
            self.record_failure(exc, task=task)
            raise
        except asyncio.CancelledError:
            self.record_failure(ObservationError("cancelled"), task=task)
            raise
        except OSError:
            self._record_outcome("interrupted")
            raise
        except StaleCheckpoint, SandboxLost, OpenSandboxUnavailable:
            raise
        except ValueError:
            self._record_outcome("invalid")
            raise ObservationError("invalid") from None
        finally:
            self._directed_cancellations.discard(task)
            self._file_task = None
            local_observer_fd.reset(lifetime)

    def file_result(self) -> bool:
        if self._file is not None and self._file.done():
            file = self._file
            if not file.cancelled() and isinstance(file.exception(), ObservationRetirementUnknown):
                # Keep the uncertain operation attached to the durable session fence.
                file.result()
            self._file = None
            if not file.cancelled():
                file.result()
                return True
        return False

    def fence(self, *, cancel_reader: bool = True) -> None:
        with self._writes:
            self._fence_locked(cancel_reader=cancel_reader)

    def _fence_locked(self, *, cancel_reader: bool) -> None:
        with self._lock:
            if not self._current:
                return
            self._current = False
            self._pending = None
        self._loop.call_soon_threadsafe(partial(self._cancel, cancel_reader))

    def _cancel(self, cancel_reader: bool = True) -> None:
        # A queued fence can outlive receive(). Never interrupt the adapter's exit proof.
        if cancel_reader and not self.reader_ending():
            self._cancel_task(self._reader_task)
        self._cancel_task(self._file_task)

    def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done() or task.cancelling():
            return
        stop = task.get_context().get(observation_transport.file_cancellation)
        deferred = stop is not None and stop.owner is task and stop.defer_stop()
        if not deferred and not task.cancel():
            return
        self._directed_cancellations.add(task)

    def record_failure(
        self, error: ObservationError, *, task: asyncio.Task[None] | None = None
    ) -> None:
        if isinstance(error, ObservationRetirementUnknown) or error.code == "cancelled":
            if task not in self._directed_cancellations:
                self._record_outcome("interrupted")
        else:
            self._record_outcome(error.code)

    def _record_outcome(self, outcome: DeliveryOutcome) -> None:
        with self._lock:
            if _OUTCOME_PRIORITY.get(outcome, 3) > _OUTCOME_PRIORITY.get(self._delivery_outcome, 3):
                self._delivery_outcome = outcome

    def delivery_outcome(self) -> DeliveryOutcome:
        with self._lock:
            return self._delivery_outcome

    def futures(self) -> tuple[Future[None], ...]:
        return tuple(future for future in (self._reader, self._file) if future is not None)

    def active(self) -> bool:
        with self._lock:
            return self._current

    def reader_done(self) -> bool:
        return self._reader is not None and self._reader.done()

    def reader_ending(self) -> bool:
        with self._lock:
            return not self._effects_open

    def retired(self) -> bool:
        """Return only after the exact transport teardown and owned transfer ended."""
        if any(not future.done() for future in self.futures()):
            return False
        if self._reader is not None and not self._retirement_proved:
            raise ObservationRetirementUnknown()
        for future in self.futures():
            if not future.cancelled() and isinstance(
                future.exception(), ObservationRetirementUnknown
            ):
                raise ObservationRetirementUnknown()
        return True

    def detach_lifetime(self) -> int | None:
        """Drop the owner reference only after every possible submitter has exited."""
        with self._lock:
            if (
                self._current
                or self._reader is None
                or any(not future.done() for future in self.futures())
                or self._reader_task is not None
                or self._file_task is not None
            ):
                raise ObservationRetirementUnknown()
            descriptor, self.lifetime_fd = self.lifetime_fd, None
            return descriptor


class ObservationSessions:
    """One event loop and fixed slots for all runs owned by this Control process."""

    def __init__(
        self,
        opener: OpenObservation,
        registry: Registry,
        *,
        clock: Clock = time.monotonic,
        owns_local_transport: bool = False,
    ) -> None:
        self._opener = opener
        self._registry = registry
        self._clock = clock
        self._owns_local_transport = owns_local_transport
        self._loop = asyncio.new_event_loop()
        self._thread = Thread(target=self._loop.run_forever, name="observation-io", daemon=True)
        self._sessions: dict[str, Session] = {}
        self._ready = Event()

    def wait_for_frame(self, timeout: float) -> None:
        self._ready.wait(timeout)
        # A single consumer checks every slot on the next pass, including arrivals
        # between wait and clear. Only the hint is shared, never the frames.
        self._ready.clear()

    def __enter__(self) -> ObservationSessions:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        for session in self._sessions.values():
            session.fence()
        futures = [future for session in self._sessions.values() for future in session.futures()]
        outstanding = wait(futures, timeout=TEARDOWN_SECONDS).not_done
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=TEARDOWN_SECONDS)
        if self._thread.is_alive():
            raise ObservationRetirementUnknown()
        if outstanding:
            raise ObservationRetirementUnknown()
        self._loop.close()
        unknown = False
        for run_id in tuple(self._sessions):
            try:
                self.close(run_id)
            except ObservationRetirementUnknown:
                unknown = True
        if unknown:
            raise ObservationRetirementUnknown()

    def open(self, resource: Resource, source: FactSource) -> Session | None:
        run_id = source.address.run_id
        assert run_id not in self._sessions
        if len(self._sessions) == LIVE_SLOTS:
            return None
        reservation = None
        descriptor = None
        if self._owns_local_transport and isinstance(resource, Path):
            nonce = uuid.uuid4().hex
            path = self._lifetime_path(run_id, nonce)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            descriptor, identity = lock_observer_file(path, None)
            reservation = ObserverReservation(source=source, nonce=nonce, local_file=identity)
        try:
            reservation, next_fact = self._registry.reserve_observer(source, reservation)
        except BaseException:
            if descriptor is not None:
                try:
                    remove_observer_file(path, descriptor)
                finally:
                    os.close(descriptor)
            raise
        session = Session(
            reservation,
            self._registry,
            self._loop,
            self._clock,
            notify_frame=self._ready.set,
            lifetime_fd=descriptor,
        )
        self._sessions[run_id] = session
        session.start(
            self._opener,
            resource,
            ObservationRequest(source=source, next_fact=next_fact, lease_ms=LEASE_MS),
        )
        return session

    def close(self, run_id: str) -> bool:
        session = self._sessions.get(run_id)
        if session is None:
            return True
        session.fence()
        try:
            if not session.retired():
                return False
        except ObservationRetirementUnknown:
            if not self._owns_local_transport or session.reservation.local_file is None:
                raise
            if (descriptor := session.detach_lifetime()) is not None:
                os.close(descriptor)
            if not self.retire_inherited(session.reservation):
                raise
            session.local_retirement_reproved = True
            del self._sessions[run_id]
            return True
        descriptor = session.detach_lifetime() if session.lifetime_fd is not None else None
        try:
            try:
                self._registry.clear_observer(session.reservation)
            except StaleCheckpoint:
                # This execution is already gone. Keep any newer durable permit.
                pass
            if descriptor is not None:
                remove_observer_file(
                    self._lifetime_path(run_id, session.reservation.nonce), descriptor
                )
        finally:
            if descriptor is not None:
                os.close(descriptor)
        del self._sessions[run_id]
        return True

    def _lifetime_path(self, run_id: str, nonce: str) -> Path:
        return run_directory(self._registry.root, run_id) / "observer-lifetime" / f"{nonce}.lock"

    def retire_inherited(self, permit: ObserverReservation) -> bool:
        if not self._owns_local_transport or permit.local_file is None:
            return False
        path = self._lifetime_path(permit.source.address.run_id, permit.nonce)
        try:
            descriptor, _ = lock_observer_file(path, permit.local_file)
        except OSError, ValueError:
            return False
        try:
            self._registry.clear_inherited_local_observer(permit)
            remove_observer_file(path, descriptor)
        except StaleCheckpoint:
            return False
        finally:
            os.close(descriptor)
        return True

    def file_capacity_available(self) -> bool:
        return sum(item.file_running for item in self._sessions.values()) < FILE_SLOTS

    def start_file(self, session: Session, transfer: Callable[[], Awaitable[None]]) -> bool:
        with session.guard():
            if (
                self._sessions.get(session.source.address.run_id) is not session
                or session.file_running
                or not self.file_capacity_available()
            ):
                return False
            session.file_result()
            # End or a terminal View may have arrived during the artifact checkpoint read.
            if session.file_admission_closed:
                return False
            session.start_file(transfer)
        return True
