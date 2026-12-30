"""Track writable ACPX output handles across adapter and child process lifetimes."""

import json
import os
import stat
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Literal, TypedDict

from factory.database.sqlite.adapter import storage_file
from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.workflow_core import Invalid

_ERROR_TAIL_BYTES = 64 * 1024
_PAUSE_SCAN_BYTES = 1024 * 1024
_TERMINAL_STOP_REASONS = {"end_turn", "max_tokens", "max_turn_requests", "refusal"}


class ProviderPause(TypedDict):
    kind: Literal["rate_limit", "authorization", "retry"]
    resume_after: float | None


@dataclass(frozen=True)
class ProviderPauseObservation:
    pause: ProviderPause | None = None
    ended: bool = False


def _retry_time(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp.timestamp() if timestamp.tzinfo is not None else None
    except ValueError, OverflowError, OSError:
        return None


def _pause_update(update: object) -> tuple[bool, ProviderPause | None]:
    if not isinstance(update, dict) or update.get("sessionUpdate") != "session_info_update":
        return False, None
    meta = update.get("_meta")
    if (
        not isinstance(meta, dict)
        or "opencode/retry" not in meta
        or "opencode/child-session" in meta
    ):
        return False, None
    retry = meta["opencode/retry"]
    if retry is None:
        return True, None
    if not isinstance(retry, dict) or not isinstance(error := retry.get("error"), dict):
        return False, None
    paused: ProviderPause = {
        "kind": "rate_limit" if error.get("type") == "provider.rate-limit" else "retry",
        "resume_after": _retry_time(retry.get("nextRetryAt")),
    }
    return True, paused


def _terminal_pause(error: object, returned_at: float | None) -> ProviderPause | None:
    if not isinstance(error, dict) or not isinstance(data := error.get("data"), dict):
        return None
    name = data.get("errorName")
    if name == "provider.rate-limit":
        millis: object = data.get("retryAfterMs")
        until = (
            returned_at + millis / 1000
            if returned_at is not None
            and isinstance(millis, (int, float))
            and not isinstance(millis, bool)
            and 0 <= millis <= 86_400_000
            else None
        )
        return {"kind": "rate_limit", "resume_after": until}
    if isinstance(name, str) and name.startswith("provider.") and data.get("status") in (401, 403):
        return {"kind": "authorization", "resume_after": None}
    return None


def _read_prompt(path: Path) -> bytes | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, info):
                return None
            data = stream.read(_PAUSE_SCAN_BYTES + 1)
    except OSError:
        return None
    return data if len(data) <= _PAUSE_SCAN_BYTES else None


def _terminal_result(frame: dict[str, object]) -> bool:
    result = frame.get("result")
    return (
        "error" not in frame
        and isinstance(result, dict)
        and isinstance(reason := result.get("stopReason"), str)
        and reason in _TERMINAL_STOP_REASONS
    )


def _bound_pause(data: bytes, outcome: LedgerEvent | None) -> ProviderPauseObservation:
    request: str | int | None = None
    session: str | None = None
    pause = None
    ended = False
    terminal: dict[str, object] | None = None
    complete = data.endswith(b"\n")
    for line in data.splitlines():
        try:
            frame = json.loads(line)
        except ValueError, RecursionError:
            complete = False
            continue
        if not isinstance(frame, dict):
            complete = False
            continue
        if frame.get("jsonrpc") != "2.0":
            continue
        method = frame.get("method")
        params = frame.get("params")
        identifier = frame.get("id")
        if method == "session/prompt":
            if (
                request is not None
                or not isinstance(identifier, str | int)
                or isinstance(identifier, bool)
            ):
                return ProviderPauseObservation()
            raw_session = params.get("sessionId") if isinstance(params, dict) else None
            if not isinstance(raw_session, str) or not raw_session:
                return ProviderPauseObservation()
            session = raw_session
            request = identifier
        elif request is not None and method == "session/update" and "id" not in frame:
            if not isinstance(params, dict) or params.get("sessionId") != session:
                continue
            read, current = _pause_update(params.get("update"))
            if read and terminal is not None:
                return ProviderPauseObservation()
            if read:
                ended = current is None and (pause is not None or ended)
                pause = current
        elif (
            request is not None
            and "method" not in frame
            and type(identifier) is type(request)
            and identifier == request
        ):
            if terminal is not None:
                return ProviderPauseObservation()
            terminal = frame
    if terminal is not None:
        returned = outcome if outcome and outcome["event"] == "transport_returned" else None
        terminal_pause = _terminal_pause(
            terminal.get("error"), returned["at"] if returned else None
        )
        if terminal_pause is not None:
            return ProviderPauseObservation(pause=terminal_pause)
        confirmed = returned is not None and returned.get("exit_code") == 0
        return ProviderPauseObservation(
            ended=complete
            and confirmed
            and _terminal_result(terminal)
            and (ended or pause is not None)
        )
    if outcome is not None:
        return ProviderPauseObservation()
    return ProviderPauseObservation(pause=pause, ended=complete and ended)


def current_provider_pause_observation(
    root: Path, state: State, dispatch_id: str
) -> ProviderPauseObservation:
    """Read pause evidence from the current dispatch's captured prompt stream."""
    outcome = None
    for event in reversed(state["events"]):
        if event.get("dispatch_id") != dispatch_id or event.get("operation") != "prompt":
            continue
        if event["event"] in {"transport_interrupted", "transport_returned"}:
            if event.get("status") == "stale" or outcome is not None:
                return ProviderPauseObservation()
            outcome = event
        elif event["event"] == "transport_requested":
            stream = event.get("stdout")
            if stream is None or stream not in state.get("transport_artifacts", []):
                return ProviderPauseObservation()
            if not event.get("node") or not event.get("session"):
                return ProviderPauseObservation()
            if outcome is not None and any(
                outcome.get(key) != event.get(key) for key in ("stdout", "node", "session")
            ):
                return ProviderPauseObservation()
            try:
                data = _read_prompt(storage_file(root, stream))
            except OSError, ValueError:
                return ProviderPauseObservation()
            return _bound_pause(data, outcome) if data is not None else ProviderPauseObservation()
    return ProviderPauseObservation()


def current_provider_pause(root: Path, state: State, dispatch_id: str) -> ProviderPause | None:
    """Read any provider pause still in force for the current captured prompt."""
    return current_provider_pause_observation(root, state, dispatch_id).pause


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
