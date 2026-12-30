"""Run a bounded observation on one verified receiver execution."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    OBSERVATION_STDERR_BYTES,
    ErrorCode,
    ObservationDecoder,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
)
from factory.isolated_runs.observer import (
    SUPERVISED_EXITS,
    local_observer_fd,
    supervised_observer,
)

if TYPE_CHECKING:
    from pathlib import Path

OPEN_SECONDS = 4.0
FIRST_FRAME_SECONDS = 2.5
IDLE_SECONDS = 1.5
LOCAL_REAP_SECONDS = 0.25
REMOTE_REAP_SECONDS = 1.0

_ERROR_CODES: tuple[ErrorCode, ...] = (
    "binding",
    "interrupted",
    "invalid",
    "limit",
    "source",
    "cancelled",
)
_DIAGNOSTICS = {f"observation-{code}\n".encode(): code for code in _ERROR_CODES}
_DIAGNOSTIC_BYTES = max(map(len, _DIAGNOSTICS))


class ObservationRetirementUnknown(ObservationError):
    """The route did not prove retirement of its submitted reader."""

    def __init__(self) -> None:
        super().__init__("interrupted")


@dataclass
class FileCancellation:
    """Keep the file owner alive through bounded response acquisition and teardown."""

    owner: asyncio.Task[None]
    closing: bool = False
    requested: bool = False
    acquiring: asyncio.Timeout | None = None

    def defer_stop(self) -> bool:
        phase = self.acquiring
        if phase is None and not self.closing:
            return False
        if phase is not None and not self.requested and not phase.expired():
            # Only shorten the existing request deadline. Repeated EOF/fence notifications
            # cannot restart the wait for the response handle we need to close.
            deadline = asyncio.get_running_loop().time() + REMOTE_REAP_SECONDS
            current = phase.when()
            if current is None or deadline < current:
                phase.reschedule(deadline)
        self.requested = True
        return True


file_cancellation: ContextVar[FileCancellation | None] = ContextVar(
    "file_cancellation", default=None
)


def check_file_cancellation() -> None:
    if (stop := file_cancellation.get()) is not None and stop.requested:
        raise asyncio.CancelledError


class RecordExecution(Protocol):
    def __call__(
        self, execution_id: str, *, docker_command_sha256: str | None = None
    ) -> Awaitable[None]: ...


class ReceiverOutput(Protocol):
    @property
    def command_seconds(self) -> float: ...

    def started(self) -> None: ...

    def retired(self) -> None: ...

    async def stdout(self, data: bytes, *, received_at: float | None = None) -> None: ...

    def stderr(self, data: bytes) -> None: ...


class ObservationSession:
    def __init__(
        self, request: ObservationRequest, execute: Callable[[ObservationSession], Awaitable[int]]
    ) -> None:
        self._decoder = ObservationDecoder(request)
        self._execute = execute
        self._slot: ObservationFrame | None = None
        self._readable = asyncio.Event()
        self._writable = asyncio.Event()
        self._writable.set()
        self._stderr_bytes = 0
        self._diagnostic = bytearray()
        self._done = False
        self._failure: ObservationError | None = None
        self._started = False
        self._phase: asyncio.Timeout
        self._open_until = asyncio.get_running_loop().time() + OPEN_SECONDS
        self._deadline = self._open_until + request.lease_ms / 1_000
        self.command_seconds = FIRST_FRAME_SECONDS + request.lease_ms / 1_000

    def started(self) -> None:
        """The verified route is starting its command. Apply the first-frame budget."""
        now = asyncio.get_running_loop().time()
        if self._started or now >= self._open_until:
            raise ObservationError("interrupted")
        self._started = True
        self._phase.reschedule(min(self._deadline, now + FIRST_FRAME_SECONDS))

    def retired(self) -> None:
        # The observation owner receives proof from the scoped transport's exit.
        pass

    async def stdout(self, data: bytes, *, received_at: float | None = None) -> None:
        """Only a route's verified execution may feed bytes."""
        frames = self._decoder.feed(data, received_at=received_at)
        while True:
            await self._writable.wait()
            frame = next(frames, None)
            if frame is None:
                return
            if self._phase.expired():
                raise ObservationError("interrupted")
            self._phase.reschedule(
                min(self._deadline, asyncio.get_running_loop().time() + IDLE_SECONDS)
            )
            self._slot = frame
            self._writable.clear()
            self._readable.set()

    def stderr(self, data: bytes) -> None:
        """Retain at most an exact receiver error prefix. Never expose raw output."""
        total = self._stderr_bytes + len(data)
        if total <= _DIAGNOSTIC_BYTES and len(self._diagnostic) == self._stderr_bytes:
            self._diagnostic.extend(data)
        if not any(message.startswith(self._diagnostic) for message in _DIAGNOSTICS):
            self._diagnostic.clear()
        self._stderr_bytes = total
        if self._stderr_bytes > OBSERVATION_STDERR_BYTES:
            raise ObservationError("limit")

    async def receive(self) -> ObservationFrame | None:
        await self._readable.wait()
        if self._slot is not None:
            frame = self._slot
            self._slot = None
            self._writable.set()
            if not self._done:
                self._readable.clear()
            return frame
        if self._failure is not None:
            raise self._failure
        return None

    async def _read(self) -> None:
        try:
            async with asyncio.timeout_at(self._open_until) as phase:
                self._phase = phase
                status = await self._execute(self)
                if status and self._stderr_bytes == len(self._diagnostic):
                    if (code := _DIAGNOSTICS.get(bytes(self._diagnostic))) is not None:
                        raise ObservationError(code)
                self._decoder.finish(status)
        except ObservationError as exc:
            self._failure = exc
            self._slot = None
        except OSError, TimeoutError, subprocess.TimeoutExpired:
            self._failure = ObservationError("interrupted")
            self._slot = None
        except asyncio.CancelledError:
            self._failure = ObservationError("cancelled")
            self._slot = None
            raise
        except Exception:
            self._failure = ObservationError("source")
            self._slot = None
        finally:
            self._done = True
            self._readable.set()

    async def _close(self, task: asyncio.Task[None]) -> None:
        if not task.done() and not self._done:
            # Discard any pending frame before interrupting the producer.
            self._slot = None
            self._decoder.cancel()
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Even when the caller skipped receive(), retirement uncertainty must escape.
        if isinstance(self._failure, ObservationRetirementUnknown):
            raise self._failure
        if not task.cancelled() and (failure := task.exception()) is not None:
            raise failure


@asynccontextmanager
async def observation_session(
    request: ObservationRequest, execute: Callable[[ObservationSession], Awaitable[int]]
) -> AsyncIterator[ObservationSession]:
    session = ObservationSession(request, execute)
    task = asyncio.create_task(session._read())
    try:
        yield session
    finally:
        # This cleanup may need to prove remote retirement after the calling task is cancelled.
        close = asyncio.create_task(session._close(task))
        cancelled = False
        while not close.done():
            try:
                await asyncio.shield(close)
            except asyncio.CancelledError:
                cancelled = True
        if close.cancelled():
            raise ObservationRetirementUnknown()
        close.result()
        if cancelled:
            raise asyncio.CancelledError


async def _read_pipe(descriptor: int) -> bytes:
    loop = asyncio.get_running_loop()
    readable = asyncio.Event()
    loop.add_reader(descriptor, readable.set)
    try:
        while True:
            await readable.wait()
            try:
                return os.read(descriptor, OBSERVATION_CHUNK_BYTES)
            except BlockingIOError:
                readable.clear()
    finally:
        loop.remove_reader(descriptor)


async def _wait(process: subprocess.Popen[bytes]) -> int:
    while (status := process.poll()) is None:
        await asyncio.sleep(0.01)
    return status


async def _drain(descriptor: int) -> None:
    while await _read_pipe(descriptor):
        pass


async def pipe_receiver(
    output: ReceiverOutput,
    argv: tuple[str, ...],
    cwd: Path,
    env: Mapping[str, str] | None,
    *,
    docker: bool = False,
    initialize: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Read the supervisor directly or through one foreground Docker exec."""
    descriptor = None if docker else local_observer_fd.get()
    if not docker:
        argv = supervised_observer(
            argv[0], argv, output.command_seconds, stdin=True, lifetime_fd=descriptor
        )
    output.started()
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(descriptor,) if descriptor is not None else (),
        )
    except OSError:
        output.retired()
        raise
    retired = False
    initialized = initialize is None
    try:
        assert process.stdout is not None and process.stderr is not None
        stdout, stderr = process.stdout, process.stderr
        os.set_blocking(stdout.fileno(), False)
        os.set_blocking(stderr.fileno(), False)

        async def read_stdout() -> None:
            while data := await _read_pipe(stdout.fileno()):
                await output.stdout(data)

        async def read_stderr() -> None:
            while data := await _read_pipe(stderr.fileno()):
                output.stderr(data)

        pipes: tuple[asyncio.Task[None], ...] = ()
        try:
            if initialize is not None:
                await initialize()
                initialized = True
            pipes = (asyncio.create_task(read_stdout()), asyncio.create_task(read_stderr()))
            await asyncio.gather(*pipes)
            status = await _wait(process)
        finally:
            for reader in pipes:
                reader.cancel()
            await asyncio.gather(*pipes, return_exceptions=True)
            # The same stdin EOF requests that either supervisor stop and wait for its child.
            # Only its real exit status proves retirement.
            assert process.stdin is not None
            process.stdin.close()
            try:
                async with asyncio.timeout(REMOTE_REAP_SECONDS if docker else LOCAL_REAP_SECONDS):
                    async with asyncio.TaskGroup() as drains:
                        drains.create_task(_drain(stdout.fileno()))
                        drains.create_task(_drain(stderr.fileno()))
                    confirmed = await _wait(process)
            except TimeoutError:
                if docker:
                    await _kill(process)
                raise ObservationRetirementUnknown() from None
            retired = confirmed in SUPERVISED_EXITS
    finally:
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        if not retired or not initialized:
            raise ObservationRetirementUnknown() from None
        output.retired()
    return status


async def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        # The uncollected child PID cannot be reused, and no process group is signalled.
        process.kill()
        try:
            async with asyncio.timeout(LOCAL_REAP_SECONDS):
                await _wait(process)
        except TimeoutError:
            raise ObservationRetirementUnknown() from None
