"""Read a prepared workspace without creating it."""

import os
import stat
from contextvars import ContextVar
from pathlib import Path

from factory.isolated_runs.service import protected_directory
from factory.isolated_runs.worktree import receiver_command
from factory.runtime.workflow_core import require

_WORKSPACE_UNAVAILABLE = "overfactory-observer:workspace-unavailable"
SUPERVISED_FAILURE = 76
SUPERVISED_CANCEL = 77
SUPERVISED_EXITS = frozenset({0, SUPERVISED_FAILURE, SUPERVISED_CANCEL})
local_observer_fd: ContextVar[int | None] = ContextVar("local_observer_fd", default=None)
_ENTER_WORKSPACE = """\
if ! cd "$1" 2>/dev/null; then
    printf '%s\\n' "$2"
    exit 0
fi
shift 2
exec "$@"
"""


class ObserverWorkspaceUnavailable(ValueError):
    """The provider is reachable but the prepared workspace cannot be entered."""


def observer_command(workspace: str, control_directory: str) -> tuple[str, ...]:
    argv = receiver_command("observe", control_directory, posix=True, read_only=True)
    return ("sh", "-ec", _ENTER_WORKSPACE, "sh", workspace, _WORKSPACE_UNAVAILABLE, *argv)


def check_observer_output(output: str) -> str:
    if output.strip() == _WORKSPACE_UNAVAILABLE:
        raise ObserverWorkspaceUnavailable("Cannot enter the prepared workspace")
    return output


def lock_observer_file(path: Path, expected: tuple[int, int] | None) -> tuple[int, tuple[int, int]]:
    """Use the same locked description from permit publication to exact child exit."""
    import fcntl

    protected_directory(path.parent, os.geteuid(), 0o077)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if expected is None:
        flags |= os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(descriptor)
        identity = (info.st_dev, info.st_ino)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and info.st_size == 0
            and not info.st_mode & 0o077
            and (expected is None or identity == expected)
            and os.path.samestat(info, path.lstat()),
            "Local observation proof file changed",
        )
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, identity


def remove_observer_file(path: Path, descriptor: int) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if os.path.samestat(current, os.fstat(descriptor)):
        path.unlink()


# The supervisor owns and waits for the exact child it starts. The receiver's own
# kernel timer remains necessary when the host or this supervisor disappears.
_SUPERVISE = """\
import os
import select
import signal
import subprocess
import sys
import time

deadline = time.monotonic() + float(sys.argv[1])
watch_input = sys.argv[2] == "stdin"
failure = int(sys.argv[3])
cancelled = int(sys.argv[4])
descriptor = int(sys.argv[5])
stopping = False

def stop_reader(*_):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, stop_reader)
signal.signal(signal.SIGINT, stop_reader)

def input_closed(wait):
    ready, _, _ = select.select([0], [], [], wait)
    return bool(ready) and not os.read(0, 1)

if stopping or watch_input and input_closed(0):
    os._exit(cancelled)

with subprocess.Popen(
    sys.argv[7:],
    stdin=subprocess.DEVNULL,
    pass_fds=(descriptor,) if descriptor >= 0 else (),
) as reader:
    result = failure
    while not stopping and time.monotonic() < deadline:
        status = reader.poll()
        if status is not None:
            result = 0 if status == 0 else failure
            break
        if watch_input:
            if input_closed(0.025):
                result = cancelled
                break
        else:
            time.sleep(0.025)
    if stopping:
        result = cancelled
    if reader.poll() is None:
        reader.kill()
        reader.wait()
# The child has been reaped. Avoid a late interrupt replacing its proved status
# during interpreter shutdown, when Python restores default signal handlers.
os._exit(result)
"""


def supervised_observer(
    executable: str,
    argv: tuple[str, ...],
    duration: float,
    *,
    stdin: bool = False,
    lifetime_fd: int | None = None,
    reservation_nonce: str = "",
) -> tuple[str, ...]:
    """Scope the hard outer limit and cancellation to a single receiver child."""
    return (
        executable,
        "-I",
        "-B",
        "-S",
        "-c",
        _SUPERVISE,
        str(duration),
        "stdin" if stdin else "lease",
        str(SUPERVISED_FAILURE),
        str(SUPERVISED_CANCEL),
        str(lifetime_fd if lifetime_fd is not None else -1),
        reservation_nonce,
        *argv,
    )
