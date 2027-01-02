"""Run commands with bounded waits and durable logs; callers interpret results."""

import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, Protocol, TypedDict

from factory.checks.command import validate_execution


class Process(Protocol):
    """A started process whose kill method stops its configured execution scope."""

    @property
    def pid(self) -> int: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...


class Spawn(Protocol):
    def __call__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        stdin: BinaryIO | int,
        stdout: BinaryIO,
        stderr: BinaryIO,
        start_new_session: bool,
    ) -> Process: ...


class ProcessResult(TypedDict):
    exit_code: int | None
    error: str | None


class _Subprocess:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        *,
        group: bool,
        destinations: tuple[BinaryIO, BinaryIO] | None,
    ) -> None:
        self._process = process
        self._group = group
        self._destinations = destinations

    @property
    def pid(self) -> int:
        return self._process.pid

    def wait(self, timeout: float | None = None) -> int:
        destinations = self._destinations
        if destinations is not None:
            stdout, stderr = self._process.stdout, self._process.stderr
            assert stdout is not None and stderr is not None
            self._destinations = None
            deadline = time.monotonic() + timeout if timeout is not None else None
            with stdout, stderr, selectors.DefaultSelector() as selector:
                selector.register(stdout, selectors.EVENT_READ, destinations[0])
                selector.register(stderr, selectors.EVENT_READ, destinations[1])
                while selector.get_map():
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        assert timeout is not None
                        raise subprocess.TimeoutExpired(self._process.args, timeout)
                    for key, _ in selector.select(remaining):
                        if chunk := os.read(key.fd, 65536):
                            key.data.write(chunk)
                            key.data.flush()
                        else:
                            selector.unregister(key.fd)
            timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        return self._process.wait(timeout=timeout)

    def kill(self) -> None:
        if self._destinations is not None:
            assert self._process.stdout is not None and self._process.stderr is not None
            self._process.stdout.close()
            self._process.stderr.close()
            self._destinations = None
        if self._group:
            os.killpg(self.pid, signal.SIGKILL)
        else:
            self._process.kill()


def start_process(
    argv: list[str],
    *,
    cwd: Path,
    stdin: BinaryIO | int,
    stdout: BinaryIO,
    stderr: BinaryIO,
    start_new_session: bool,
    env: Mapping[str, str] | None = None,
    pipe_logs: bool = False,
) -> Process:
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=stdin,
        stdout=subprocess.PIPE if pipe_logs else stdout,
        stderr=subprocess.PIPE if pipe_logs else stderr,
        start_new_session=start_new_session,
        env=env,
    )
    return _Subprocess(
        process, group=start_new_session, destinations=(stdout, stderr) if pipe_logs else None
    )


def run_process(
    execution: object,
    cwd: Path,
    output: Path,
    on_started: Callable[[int], None] | None = None,
    *,
    stderr: Path | None = None,
    input_bytes: bytes | None = None,
    popen: Spawn | None = None,
    separate_group: bool = True,
    on_deadline: Callable[[int, float], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
    """Return exit_code/error facts, never a gate verdict.

    Logs are exclusive files. Optional stdin is spooled, avoiding pipe deadlocks.
    Publish PID before waiting. Reap the process after interruption or timeout;
    on POSIX kill its process group, including children. Windows kills the direct
    process only. The caller owns authorization, input hashes and receipt identity.
    """
    execution = validate_execution(execution)
    if "stages" in execution:
        raise ValueError("Composite execution cannot be run as a physical command")
    code, error = None, None
    with ExitStack() as stack:
        stdout = stack.enter_context(output.open("xb"))
        err = stack.enter_context(stderr.open("xb")) if stderr is not None else stdout
        stdin: BinaryIO | int = subprocess.DEVNULL
        if input_bytes is not None:
            stdin = stack.enter_context(tempfile.TemporaryFile())
            stdin.write(input_bytes)
            stdin.seek(0)
        try:
            spawn: Spawn = partial(start_process, env=env) if popen is None else popen
            process = spawn(
                execution["argv"],
                cwd=cwd,
                stdin=stdin,
                stdout=stdout,
                stderr=err,
                start_new_session=os.name == "posix" and separate_group,
            )
            try:
                if on_started is not None:
                    on_started(process.pid)
                timeout = execution["timeout_seconds"]
                if on_deadline is None:
                    code = process.wait(timeout=timeout)
                else:
                    deadline = time.monotonic() + timeout
                    on_deadline(process.pid, deadline)
                    code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except BaseException:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
                raise
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            error = type(exc).__name__ + (": " + str(exc) if str(exc) else "")
        finally:
            for log in {stdout, err}:
                log.flush()
                os.fsync(log.fileno())
    return {"exit_code": code, "error": error}


def require_group_exit(pid: int | None) -> None:
    """Confirm a reaped command left no descendants before accepting its output."""
    if pid is None or os.name != "posix":
        return
    deadline = None
    while True:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            # Darwin can return EPERM while a group has only zombies. Only ESRCH
            # proves disappearance. Never signal a group after losing sight of it.
            if sys.platform != "darwin":
                raise
            if deadline is None:
                deadline = time.monotonic() + 0.5
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Cannot confirm command process group exit") from exc
            time.sleep(min(remaining, 0.02))
            continue
        if deadline is None:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        raise ValueError("Command left a process group; reconcile the original attempt")


def exit_error(code: int | None) -> str | None:
    if code is None or code < 0:
        return "Command stopped without a normal exit"
    return None


def execute_check(
    execution: object,
    cwd: Path,
    output: Path,
    on_started: Callable[[int], None],
    *,
    popen: Spawn | None = None,
) -> tuple[int | None, Literal["PASS", "FAIL", "BLOCKED"], str | None]:
    """Implement receipts interpret a normal nonzero command exit as FAIL."""
    result = run_process(execution, cwd, output, on_started, popen=popen)
    code = result["exit_code"]
    error = result["error"] or exit_error(code)
    status: Literal["PASS", "FAIL", "BLOCKED"] = (
        "BLOCKED" if error else "PASS" if code == 0 else "FAIL"
    )
    return code, status, error
