"""POSIX SQLite header reader ownership, deadlines and wire boundaries."""

import os
import selectors
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import patch

import pytest

from factory.database.sqlite import header_reader, layout

pytestmark = [
    pytest.mark.level("integration"),
    pytest.mark.skipif(os.name != "posix", reason="POSIX header pipe"),
]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Path]:
    header_reader.close()
    path = tmp_path / "store-\n-π"
    path.write_bytes(b"a" * 20)
    try:
        yield path
    finally:
        header_reader.close()


def test_reader_reopens_each_file_and_reaps_on_eof(store: Path) -> None:
    with patch.object(header_reader, "_start", wraps=header_reader._start) as start:
        assert layout._isolated_file_read(store, 2) == b"a" * 20
        child = header_reader._child
        assert child is not None and child.poll() is None
        store.unlink()
        store.write_bytes(b"new")
        assert layout._isolated_file_read(store, 2) == b"new"
        with header_reader._lock, pytest.raises(layout.RecoveryReadTimeout):
            layout._isolated_file_read(store, 0.01)
        assert layout._isolated_file_read(store, 2) == b"new"
        start.assert_called_once()
        header_reader.close()
        assert child.returncode == 0


def test_unsafe_file_retires_reader_without_retry(store: Path) -> None:
    with patch.object(header_reader, "_start", wraps=header_reader._start) as start:
        assert layout._isolated_file_read(store, 2) == b"a" * 20
        child = header_reader._child
        assert child is not None
        link = store.with_name("link")
        link.symlink_to(store)
        with pytest.raises(sqlite3.DatabaseError):
            layout._isolated_file_read(link, 2)
        start.assert_called_once()
        child.wait(timeout=2)
        assert layout._isolated_file_read(store, 2) == b"a" * 20
        assert start.call_count == 2


def test_concurrent_requests_receive_only_their_own_header(store: Path) -> None:
    gate = Barrier(4, timeout=2)

    def request(index: int) -> bytes:
        file = store.with_name(str(index))
        file.write_bytes(bytes([index]) * 20)
        gate.wait()
        return layout._isolated_file_read(file, 2)

    with (
        patch.object(header_reader, "_start", wraps=header_reader._start) as start,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        assert list(pool.map(request, range(4))) == [bytes([i]) * 20 for i in range(4)]
        start.assert_called_once()


@pytest.mark.parametrize("response", [b"", b"\x04abc", b"\x02abc", b"\x15" + b"x" * 21, None])
def test_bad_response_retires_only_its_reader(store: Path, response: bytes | None) -> None:
    code = (
        "import time; time.sleep(30)"
        if response is None
        else f"import os; os.read(0,4098); os.write(1,{response!r})"
    )
    with (
        subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        ) as child,
        patch.object(header_reader, "_start", return_value=child) as start,
    ):
        error = layout.RecoveryReadTimeout if response is None else sqlite3.DatabaseError
        with pytest.raises(error):
            layout._isolated_file_read(store, 0.1 if response is None else 2)
        start.assert_called_once()
        assert header_reader._child is None or header_reader._child is child
        child.wait(timeout=2)


@pytest.mark.parametrize("forced", [False, True])
def test_owner_exit_and_fork_do_not_keep_a_reader_alive(store: Path, forced: bool) -> None:
    # Fork in a single-threaded disposable owner. Its descendant must not retain either pipe.
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from factory.database.sqlite import header_reader as h
from time import monotonic
assert h.read(Path(sys.argv[2]),monotonic()+2)==b'a'*20
p=h._child
assert p is not None
pid=os.fork()
if pid==0:
    os._exit(0 if h._child is None and p.stdin.closed and p.stdout.closed else 1)
assert os.waitpid(pid,0)[1]==0
print(p.pid,flush=True)
sys.stdin.buffer.read()
"""
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", code, str(Path(layout.__file__).parents[3]), str(store)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        text=True,
    ) as owner:
        assert owner.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(owner.stdout, selectors.EVENT_READ)
            if not selector.select(5):
                owner.kill()
                pytest.fail("Owner did not report its reader")
        assert os.getpgid(int(owner.stdout.readline())) == owner.pid
        if forced:
            owner.kill()
        owner.communicate(timeout=3)
        assert owner.returncode == (-9 if forced else 0)
    deadline = monotonic() + 2
    while True:
        try:
            os.killpg(owner.pid, 0)
        except ProcessLookupError:
            break
        assert monotonic() < deadline
        sleep(0.01)


def test_timeout_never_waits_or_replaces_a_reader_until_reaped(store: Path) -> None:
    assert layout._isolated_file_read(store, 2) == b"a" * 20
    child = header_reader._child
    assert child is not None
    with (
        patch.object(header_reader, "_exchange", side_effect=TimeoutError),
        patch.object(child, "poll", return_value=None),
        patch.object(child, "wait", side_effect=AssertionError("Blocking reap after timeout")),
        patch.object(header_reader, "_start", side_effect=AssertionError("Unproved retirement")),
    ):
        with pytest.raises(layout.RecoveryReadTimeout):
            layout._isolated_file_read(store, 2)
        with pytest.raises(sqlite3.DatabaseError, match="Cannot read SQLite"):
            layout._isolated_file_read(store, 2)
        assert header_reader._child is child
    child.wait(timeout=2)
    assert layout._isolated_file_read(store, 2) == b"a" * 20
    assert header_reader._child is not child
