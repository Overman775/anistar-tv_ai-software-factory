"""Serialize POSIX header reads in one child that never owns a SQLite connection."""

import atexit
import os
import selectors
import subprocess
import sys
from pathlib import Path
from threading import Lock
from time import monotonic

_lock = Lock()
_child: subprocess.Popen[bytes] | None = None


def _start() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            str(Path(__file__).with_name("recovery_files.py")),
            "--headers",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        env={},
    )


def _close_pipes(child: subprocess.Popen[bytes]) -> None:
    assert child.stdin is not None and child.stdout is not None
    child.stdin.close()
    child.stdout.close()


def close() -> None:
    """Reap the owned reader at process shutdown, before any final group signal."""
    global _child
    child = _child
    if child is None:
        return
    _close_pipes(child)
    try:
        child.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=0.25)
    _child = None


def _after_fork() -> None:
    global _child
    # The parent is the only waiter. Never keep its pipe alive in a forked child.
    if _child is not None:
        _close_pipes(_child)
        _child = None
    _lock.release()


if os.name == "posix":
    os.register_at_fork(
        before=_lock.acquire, after_in_parent=_lock.release, after_in_child=_after_fork
    )
    atexit.register(close)


def _exchange(child: subprocess.Popen[bytes], frame: bytes, deadline: float) -> bytes:
    assert child.stdin is not None and child.stdout is not None
    if monotonic() >= deadline:
        raise TimeoutError
    if os.write(child.stdin.fileno(), frame) != len(frame):
        raise OSError("Incomplete SQLite header request")
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        if not selector.select(deadline - monotonic()) or monotonic() >= deadline:
            raise TimeoutError
        # The reply is a single atomic pipe write: size byte + up to 20 header bytes.
        data = os.read(child.stdout.fileno(), 22)
    if monotonic() >= deadline:
        raise TimeoutError
    if not data or data[0] > 20 or len(data) != data[0] + 1:
        raise OSError("Invalid SQLite header response")
    return data[1:]


def read(path: Path, deadline: float) -> bytes:
    global _child
    name = os.fsencode(path.absolute())
    if not 0 < len(name) <= 4096 or b"\0" in name:
        raise OSError("Invalid SQLite header path")
    if not _lock.acquire(timeout=max(0.0, deadline - monotonic())):
        raise TimeoutError
    try:
        if monotonic() >= deadline:
            raise TimeoutError
        if _child is not None and _child.stdin is not None and _child.stdin.closed:
            if _child.poll() is None:
                raise OSError("Previous SQLite header reader has not exited")
            _child = None
        try:
            if _child is None:
                _child = _start()
                assert _child.stdin is not None and _child.stdout is not None
                os.set_blocking(_child.stdin.fileno(), False)
                os.set_blocking(_child.stdout.fileno(), False)
            return _exchange(_child, len(name).to_bytes(2) + name, deadline)
        except BaseException:
            # The request deadline includes cleanup. Keep ownership until a nonblocking
            # poll proves exit, or until close() reaps the child at process shutdown.
            if _child is not None:
                _close_pipes(_child)
                _child.kill()
                if _child.poll() is not None:
                    _child = None
            raise
    finally:
        _lock.release()
