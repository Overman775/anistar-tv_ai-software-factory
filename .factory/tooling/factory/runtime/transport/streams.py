"""Track writable ACPX output handles across adapter and child process lifetimes."""

import json
import sys
from pathlib import Path
from typing import IO

from factory.runtime.workflow_core import Invalid

_ERROR_TAIL_BYTES = 64 * 1024


def failure_reason(stdout: Path, stderr: Path, exit_code: int) -> str:
    """Read the terminal JSON-RPC error or the transport's own error output."""
    try:
        with stdout.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - _ERROR_TAIL_BYTES))
            lines = stream.read(_ERROR_TAIL_BYTES).splitlines()
        for line in reversed(lines):
            try:
                response = json.loads(line)
            except ValueError, RecursionError:
                continue
            if isinstance(response, dict) and response.get("jsonrpc") == "2.0" and "id" in response:
                error = response.get("error")
                if isinstance(error, dict) and isinstance(message := error.get("message"), str):
                    return message[:1024]
        with stderr.open(encoding="utf-8", errors="replace") as stream:
            if detail := stream.read(1024).strip():
                return detail
    except OSError as exc:
        return f"ACPX exited with code {exit_code}. Cannot read captured transport output: {exc}."
    return f"ACPX exited with code {exit_code}. See the captured transport output."


def protect_writer(stream: IO[str]) -> None:
    if sys.platform != "win32":
        import fcntl

        # Child stdout/stderr inherit this open file description. Close, never unlock it.
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def require_idle(path: Path) -> None:
    try:
        if sys.platform == "win32":
            import _winapi
            from stat import FILE_ATTRIBUTE_NORMAL

            # FILE_SHARE_READ permits readers and conflicts with every extant write handle.
            handle = _winapi.CreateFile(
                str(path),
                _winapi.GENERIC_READ,
                1,
                0,
                _winapi.OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                0,
            )
            _winapi.CloseHandle(handle)
        else:
            import fcntl

            with path.open("rb") as reader:
                fcntl.flock(reader.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        # The journaled request can precede creation of either stream.
        return
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or getattr(exc, "winerror", None) == 32:
            raise Invalid(f"Transport output locked by a writer: {path.name}") from exc
        raise
