"""Native Local worker boundary: private draft, verified snapshot transfer and cessation.

The Codex helper is standard-library-only. Direct workers load the pinned SDK from the trusted installation.
Host functions import the workflow package lazily and require an explicitly bound
managed Shared or Worktree checkout on macOS and Linux.  They never signal or reap a
foreign process; release requires a durable receipt from the original invocation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import chdir, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from factory.contracts.admission import WorkerTicket
    from factory.isolated_runs.binding import Binding, TaskDispatch
    from factory.isolated_runs.pydantic_worker.policy import Assignment, Provider
    from factory.isolated_runs.task_result import IntegrationIntent
    from factory.review.review_run import ManagedReviewJob
    from factory.runtime.contracts import State
    from factory.runtime.implement_runtime import AttemptAddress, CessationObservation
    from factory.runtime.workflow import Ledger

_CODEX_VERSIONS = {"codex-cli 0.179.0"}
if sys.platform == "darwin":
    _CODEX_VERSIONS.add("codex-cli 0.180.0")
_PERMISSION_PROFILE = "factory-local-q2"
_MCP_LIMIT = 1024 * 1024
_MAX_STREAM = 64 * 1024 * 1024
_MAX_LINE = 1024 * 1024
_DRAFT_SUFFIX = "-factory-drafts"
_SOCKET_ROOT = "overfactory-mac"
_PUBLICATION_STAGE = "publication-stage"


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_json(value: object) -> str:
    return _digest(_canonical(value).encode("utf-8"))


def _atomic_write(path: Path, data: bytes, *, mode: int = 0o600, create_only: bool = False) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink receipt: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".factory-macos-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if create_only:
            try:
                os.link(temporary, path, follow_symlinks=False)
            except FileExistsError:
                if path.is_symlink() or path.read_bytes() != data:
                    raise ValueError(f"Conflicting receipt: {path}") from None
        else:
            os.replace(temporary, path)
        try:
            parent = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            parent = -1
        if parent >= 0:
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _atomic_json(path: Path, value: object, *, create_only: bool = False) -> None:
    _atomic_write(path, (_canonical(value) + "\n").encode("utf-8"), create_only=create_only)


def _read_json(path: Path) -> object | None:
    try:
        if path.is_symlink():
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            return None
        return cast(object, json.loads(path.read_bytes()))
    except OSError, ValueError:
        return None


def process_started(pid: int) -> str | None:
    """Return a live process start identity without signaling the process."""
    return _process_start(pid, unreaped_child=False)


def _process_start(pid: int, *, unreaped_child: bool) -> str | None:
    if pid <= 0:
        return None
    if Path("/proc/self/stat").is_file():
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1]
        except FileNotFoundError, ProcessLookupError:
            return None
        fields = raw.split()
        if not fields or fields[0] == "X" or (fields[0] == "Z" and not unreaped_child):
            return None
        return fields[19]
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "stat=,lstart="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError:
        return None
    text = result.stdout.strip()
    if not text:
        return None
    parts = text.split(None, 1)
    if len(parts) != 2 or (parts[0].startswith("Z") and not unreaped_child):
        return None
    return parts[1]


def verify_process_identity(pid: int, started: str | None) -> bool:
    """Compare a process identity; unavailable or changed identity is not matched."""
    if started is None:
        return False
    return process_started(pid) == started


def _snapshot_copy(
    source: Path, target: Path, *, file_modes: dict[str, int] | None = None
) -> tuple[dict[str, dict[str, object]], str]:
    """Copy a draft tree into a protected snapshot and return its manifest."""
    if target.exists() or target.is_symlink():
        raise ValueError("Worker snapshot already exists")
    target.mkdir(mode=0o700, parents=False)
    entries: dict[str, dict[str, object]] = {}
    for directory, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
        base = Path(directory)
        keep: list[str] = []
        for name in sorted(dirnames):
            path = base / name
            relative = path.relative_to(source).as_posix()
            if path.is_symlink():
                link = os.readlink(path)
                mode = stat.S_IMODE(path.lstat().st_mode)
                destination = target / relative
                destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                os.symlink(link, destination)
                entries[relative] = {
                    "kind": "symlink",
                    "mode": 0,
                    "target": link,
                    "sha256": _digest(link.encode("utf-8")),
                }
            else:
                keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            path = base / name
            relative = path.relative_to(source).as_posix()
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                link = os.readlink(path)
                destination = target / relative
                destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                os.symlink(link, destination)
                entries[relative] = {
                    "kind": "symlink",
                    "mode": 0,
                    "target": link,
                    "sha256": _digest(link.encode("utf-8")),
                }
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Unsupported draft entry: {relative}")
            if file_modes is not None:
                mode = file_modes.get(relative, mode)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                data = stream.read()
            destination = target / relative
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            descriptor = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(destination, mode)
            entries[relative] = {
                "kind": "file",
                "mode": mode,
                "sha256": _digest(data),
            }
    return entries, _digest_json(entries)


def _parse_transport_events(raw: bytes) -> dict[str, object]:
    """Parse codex exec JSONL without trusting transport ordering."""
    result: dict[str, object] = {
        "thread_started": False,
        "thread_id": None,
        "turn_started": 0,
        "turn_completed": 0,
        "tools": [],
        "usage": None,
        "protocol_error": None,
    }
    if len(raw) > _MAX_LINE:
        result["protocol_error"] = "line_limit"
        return result
    try:
        decoded = raw.decode("utf-8")
        message = json.loads(decoded)
    except UnicodeDecodeError, ValueError:
        result["protocol_error"] = "invalid_event"
        return result
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        result["protocol_error"] = "invalid_event"
        return result
    kind = cast(str, message["type"])
    if kind == "thread.started":
        if result["thread_started"]:
            result["protocol_error"] = "extra_thread_started"
        thread_id = message.get("thread_id")
        if not isinstance(thread_id, str) or not thread_id:
            result["protocol_error"] = "invalid_thread_started"
        result["thread_started"] = True
        result["thread_id"] = thread_id if isinstance(thread_id, str) else None
    elif kind == "turn.started":
        result["turn_started"] = int(str(result["turn_started"])) + 1
    elif kind == "turn.completed":
        if int(str(result["turn_completed"])):
            result["protocol_error"] = "extra_turn_completed"
        result["turn_completed"] = int(str(result["turn_completed"])) + 1
        if isinstance(usage := message.get("usage"), dict):
            result["usage"] = usage
    elif kind in {"item.started", "item.completed"}:
        item = message.get("item")
        if isinstance(item, dict):
            tool = item.get("type")
            if tool == "agent_message" and kind == "item.completed":
                result["agent_message"] = item.get("text")
            if tool in {"command_execution", "tool_call"} and kind == "item.completed":
                tools = cast(list[object], result["tools"])
                tools.append(
                    {
                        "id": item.get("id"),
                        "type": tool,
                        "status": item.get("status"),
                        "exit_code": item.get("exit_code"),
                    }
                )
    elif kind in {"error", "turn.failed"}:
        result["protocol_error"] = "codex_error" if kind == "error" else "turn_failed"
    return result


@dataclass
class _InputStream:
    complete: bool = False
    error: str | None = None


@dataclass
class _OutputStream:
    eof: bool = False
    error: str | None = None


def _transport_order_error(parsed: dict[str, object], event: dict[str, object]) -> str | None:
    if event["thread_started"]:
        if parsed["thread_started"]:
            return "extra_thread_started"
        if parsed["turn_started"] or parsed["turn_completed"] or parsed["tools"]:
            return "out_of_order_thread_started"
    if int(str(event["turn_started"])):
        if not parsed["thread_started"] or int(str(parsed["turn_started"])):
            return "out_of_order_turn_started"
    if int(str(event["turn_completed"])):
        if (
            not parsed["thread_started"]
            or int(str(parsed["turn_started"])) != 1
            or int(str(parsed["turn_completed"]))
        ):
            return "out_of_order_turn_completed"
    return None


def _merge_transport_event(parsed: dict[str, object], event: dict[str, object]) -> None:
    if event["protocol_error"] is not None and parsed["protocol_error"] is None:
        parsed["protocol_error"] = event["protocol_error"]
    if order_error := _transport_order_error(parsed, event):
        parsed["protocol_error"] = order_error
    if event["thread_started"]:
        parsed["thread_started"] = True
        parsed["thread_id"] = event["thread_id"]
    parsed["turn_started"] = int(str(parsed["turn_started"])) + int(str(event["turn_started"]))
    parsed["turn_completed"] = int(str(parsed["turn_completed"])) + int(
        str(event["turn_completed"])
    )
    if event["usage"] is not None:
        parsed["usage"] = event["usage"]
    if "agent_message" in event and parsed["turn_started"] == 1 and not parsed["turn_completed"]:
        parsed["agent_message"] = event["agent_message"]
    cast(list[object], parsed["tools"]).extend(cast(list[object], event["tools"]))


def _read_transport(
    stream: IO[bytes],
    stdout_path: Path,
    parsed: dict[str, object],
    lock: threading.Lock,
    state: _OutputStream,
    on_turn_failed: Callable[[], None] | None = None,
) -> None:
    total = 0
    try:
        with stdout_path.open("xb") as log:
            while True:
                raw = stream.readline(_MAX_LINE + 1)
                if raw == b"":
                    state.eof = True
                    break
                total += len(raw)
                if total <= _MAX_STREAM:
                    log.write(raw)
                    log.flush()
                elif state.error is None:
                    state.error = "stdout_limit"
                line = raw.rstrip(b"\r\n")
                if not line:
                    continue
                event = _parse_transport_events(line)
                with lock:
                    _merge_transport_event(parsed, event)
                if on_turn_failed is not None and event["protocol_error"] == "turn_failed":
                    on_turn_failed()
                    on_turn_failed = None
    except OSError as exc:
        state.error = f"reader: {exc}"
    finally:
        with suppress(OSError):
            stream.close()


def _write_prompt(stream: IO[bytes], prompt: bytes, state: _InputStream) -> None:
    try:
        for offset in range(0, len(prompt), 65536):
            stream.write(prompt[offset : offset + 65536])
            stream.flush()
        stream.close()
        state.complete = True
    except (BrokenPipeError, OSError) as exc:
        state.error = f"{type(exc).__name__}: {exc}"
        with suppress(OSError):
            stream.close()


def _snapshot_result(
    draft: Path, snapshot: Path, invocation: Path
) -> tuple[dict[str, object] | None, str | None]:
    try:
        entries, digest = _snapshot_copy(draft, snapshot)
        info: dict[str, object] = {
            "path": str(snapshot),
            "manifest_sha256": digest,
            "entries": len(entries),
        }
        _atomic_json(invocation / "snapshot-manifest.json", entries)
        return info, None
    except (OSError, ValueError) as exc:
        return None, f"snapshot_failed: {exc}"


def _spawn_failure_body(
    address: dict[str, object],
    argv: list[str],
    helper_identity: dict[str, object],
    started_at: float,
    exc: OSError,
) -> dict[str, object]:
    body: dict[str, object] = {
        "schema": 2,
        "address": address,
        "status": "not_started",
        "ended": True,
        "exit_code": None,
        "channel_eof": False,
        "input_complete": False,
        "input_error": None,
        "turn_started": 0,
        "turn_completed": 0,
        "thread_started": False,
        "thread_id": None,
        "protocol_error": f"spawn_failed: {exc}",
        "tools": [],
        "usage": None,
        "argv": argv,
        "started": None,
        "helper": helper_identity,
        "snapshot": None,
        "started_at": started_at,
        "ended_at": time.time(),
    }
    body["proof_id"] = _digest_json(body)
    return body


def _prepare_helper_context(
    request: dict[str, object],
) -> tuple[dict[str, object], Path, Path, Path, bytes, dict[str, object]]:
    address = request["address"]
    if not isinstance(address, dict):
        raise ValueError("Invalid attempt address")
    invocation = Path(str(request["invocation"]))
    draft = Path(str(request["draft"]))
    snapshot = Path(str(request["snapshot"]))
    prompt_info = request["prompt"]
    if not isinstance(prompt_info, dict):
        raise ValueError("Invalid prompt reference")
    if request.get("capture") is True:
        prompt_text = prompt_info.get("text")
        if not isinstance(prompt_text, str):
            raise ValueError("Teacher request has no prompt")
        prompt_bytes = prompt_text.encode("utf-8")
    else:
        prompt_path = Path(str(prompt_info["path"]))
        if prompt_path.is_symlink() or not prompt_path.is_file():
            raise ValueError("Prompt file is unavailable")
        prompt_bytes = prompt_path.read_bytes()
    if _digest(prompt_bytes) != prompt_info["sha256"]:
        raise ValueError("Prompt changed before launch")
    if not invocation.is_absolute() or invocation.is_symlink() or not invocation.is_dir():
        raise ValueError("Invalid invocation directory")
    helper_identity: dict[str, object] = {
        "pid": os.getpid(),
        "started": process_started(os.getpid()),
    }
    _atomic_json(invocation / "helper.json", helper_identity, create_only=True)
    return (
        cast(dict[str, object], address),
        invocation,
        draft,
        snapshot,
        prompt_bytes,
        helper_identity,
    )


def _helper_argv(request: dict[str, object]) -> tuple[list[str], dict[str, str]]:
    argv = request["argv"]
    environment = request["environment"]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(item, str) for item in argv)
        or not isinstance(environment, dict)
        or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in environment.items()
        )
    ):
        raise ValueError("Invalid invocation request")
    return cast(list[str], argv), cast(dict[str, str], environment)


def _stop_requested(invocation: Path, address: dict[str, object], control: Path | None) -> bool:
    revoked = _read_json(invocation / "revoked.json")
    if isinstance(revoked, dict) and revoked.get("address") == address:
        return True
    stopped = _read_json(control / "stop.json") if control is not None else None
    return isinstance(stopped, dict) and isinstance(stopped.get("reason"), str)


def _stop_owned_group(child: subprocess.Popen[bytes]) -> None:
    # Only the creator of this new session may signal its unreaped leader's group.
    if child.returncode is not None:
        raise ValueError("Local session has already been reaped")
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)


def _wait_for_owned_worker(
    child: subprocess.Popen[bytes],
    readers: threading.Thread,
    writers: threading.Thread,
    stopped: Callable[[], bool],
) -> int:
    """Keep the original child unreaped until its pipes close or its group is stopped."""
    exit_flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    while True:
        if stopped():
            _stop_owned_group(child)
            break
        if (
            not readers.is_alive()
            and not writers.is_alive()
            and os.waitid(os.P_PID, child.pid, exit_flags) is not None
        ):
            break
        time.sleep(0.1)
    exit_code = child.wait()
    writers.join()
    readers.join()
    return exit_code


def _helper_invoke(request_path: Path) -> int:
    request = _read_json(request_path)
    if not isinstance(request, dict):
        return 2
    try:
        prepared = _prepare_helper_context(request)
        address, invocation, draft, snapshot, prompt_bytes, helper_identity = prepared
        argv_values, environment_values = _helper_argv(request)
        started_at = time.time()
        stdout_path = invocation / "stdout.jsonl"
        stderr_path = invocation / "stderr.log"
        if stdout_path.exists() or stderr_path.exists() or snapshot.exists():
            raise ValueError("Invocation artifacts already exist")
        result_path = invocation / "result.json"
        raw_control = request.get("control")
        control = Path(raw_control) if isinstance(raw_control, str) else None
        if raw_control is not None and (
            control is None
            or not control.is_absolute()
            or _invocation_path(control, str(address["dispatch_id"])) != invocation
        ):
            raise ValueError("Invalid invocation stop binding")

        def stopped() -> bool:
            if "pydantic" in request and request.get("controller_pid") != os.getppid():
                return True
            return _stop_requested(invocation, address, control)

        if "pydantic" in request:
            import asyncio

            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            from factory.isolated_runs.pydantic_worker.controller import invoke

            return asyncio.run(
                invoke(
                    request,
                    address,
                    helper_identity,
                    prompt_bytes.decode("ascii"),
                    sys.stdin.buffer.read(4096).decode("utf-8"),
                    stopped,
                )
            )

        with stderr_path.open("xb") as stderr_stream:
            try:
                if stopped():
                    raise OSError("Invocation stopped before starting its worker")
                child = subprocess.Popen(
                    argv_values,
                    cwd=str(draft),
                    env=environment_values,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr_stream,
                    close_fds=True,
                    start_new_session=True,
                )
            except OSError as exc:
                body = _spawn_failure_body(address, argv_values, helper_identity, started_at, exc)
                _atomic_json(result_path, body, create_only=True)
                return 1
        # A fast child may already have exited. Its PID stays bound until our wait below.
        started = _process_start(child.pid, unreaped_child=True)
        start = {"pid": child.pid, "started": started, "argv": argv_values}
        _atomic_json(invocation / "started.json", start, create_only=True)

        def record_turn_failure() -> None:
            _atomic_json(
                invocation / "turn-failed.json",
                {"address": address, "started": start, "helper": helper_identity},
                create_only=True,
            )

        parsed: dict[str, object] = {
            "thread_started": False,
            "thread_id": None,
            "turn_started": 0,
            "turn_completed": 0,
            "tools": [],
            "usage": None,
            "protocol_error": None,
        }
        events_lock = threading.Lock()
        stream_state = _OutputStream()
        input_state = _InputStream()
        stdout_stream, stdin_stream = child.stdout, child.stdin
        assert stdout_stream is not None and stdin_stream is not None
        readers = threading.Thread(
            target=_read_transport,
            args=(
                stdout_stream,
                stdout_path,
                parsed,
                events_lock,
                stream_state,
                record_turn_failure,
            ),
            daemon=True,
        )
        writers = threading.Thread(
            target=_write_prompt,
            args=(stdin_stream, prompt_bytes, input_state),
            daemon=True,
        )
        readers.start()
        writers.start()
        exit_code = _wait_for_owned_worker(child, readers, writers, stopped)
        snapshot_info, snapshot_error = _snapshot_result(draft, snapshot, invocation)
        with events_lock:
            parsed_events = dict(parsed)
        protocol_error = parsed_events["protocol_error"] or stream_state.error or snapshot_error
        completed = (
            exit_code == 0
            and stream_state.eof
            and input_state.complete
            and input_state.error is None
            and protocol_error is None
            and parsed_events["thread_started"] is True
            and isinstance(parsed_events["thread_id"], str)
            and bool(parsed_events["thread_id"])
            and parsed_events["turn_started"] == 1
            and parsed_events["turn_completed"] == 1
            and snapshot_info is not None
        )
        completed_body: dict[str, object] = {
            "schema": 2,
            "address": address,
            "status": "completed" if completed else ("failed" if stream_state.eof else "unknown"),
            "ended": stream_state.eof,
            "exit_code": exit_code,
            "channel_eof": stream_state.eof,
            "input_complete": input_state.complete,
            "input_error": input_state.error,
            "turn_started": parsed_events["turn_started"],
            "turn_completed": parsed_events["turn_completed"],
            "thread_started": parsed_events["thread_started"],
            "thread_id": parsed_events["thread_id"],
            "protocol_error": protocol_error,
            "tools": parsed_events["tools"],
            "usage": parsed_events["usage"],
            "argv": argv_values,
            "started": {"pid": child.pid, "started": started},
            "helper": helper_identity,
            "snapshot": snapshot_info,
            "started_at": started_at,
            "ended_at": time.time(),
        }
        if request.get("capture") is True:
            completed_body["capture"] = parsed_events.get("agent_message")
        completed_body["proof_id"] = _digest_json(completed_body)
        _atomic_json(result_path, completed_body, create_only=True)
        return 0
    except Exception as exc:
        invocation_path = request.get("invocation")
        if isinstance(invocation_path, str):
            path = Path(invocation_path)
            if path.is_dir() and not path.is_symlink():
                error_body: dict[str, object] = {
                    "schema": 1,
                    "address": request.get("address"),
                    "status": "failed",
                    "ended": False,
                    "error": type(exc).__name__
                    if "pydantic" in request
                    else f"{type(exc).__name__}: {exc}",
                }
                with suppress(OSError, ValueError):
                    _atomic_json(path / "helper-error.json", error_body, create_only=True)
        return 1


def _finding_extra_message(fields: object) -> str:
    if (
        isinstance(fields, list)
        and len(fields) == 2
        and isinstance(fields[0], str)
        and re.fullmatch(r"(?:0|[1-9][0-9]{0,3})", fields[0])
        and isinstance(fields[1], str)
        and fields[1] in {"severity", "file", "line", "fix", "unknown"}
    ):
        name = fields[1] if fields[1] != "unknown" else "an unsupported field"
        return f"Remove {name} from findings[{fields[0]}]. Resubmit on this assignment."
    return "Remove unsupported fields from findings. Resubmit on this assignment."


def _check_fields_message(fields: object) -> str:
    generic = "Correct the assigned report fields. Resubmit on this assignment."
    if not isinstance(fields, list) or not 0 < len(fields) <= 20:
        return generic
    guidance = {
        ("checks", "status"): "Use checks[{}].result instead of status",
        ("checks", "evidence"): "checks[{}].evidence must be a string",
        ("review_checks", "result"): "review_checks[{}].result must be PASS or NOT_APPLICABLE",
        ("review_checks", "evidence"): "review_checks[{}].evidence must be a nonblank string",
    }
    messages = []
    for field in fields:
        if not isinstance(field, str):
            return generic
        match = re.fullmatch(r"([a-z_]+):(0|[1-9][0-9]{0,3}):([a-z]+)", field)
        if match is None or (match[1], match[3]) not in guidance:
            return generic
        messages.append(guidance[match[1], match[3]].format(match[2]))
    return "; ".join(messages) + ". Resubmit on this assignment."


def _reject_invalid_observation(response: dict[str, Any]) -> None:
    check_id = response.get("check_id")
    missing = response.get("missing")
    if (
        isinstance(check_id, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", check_id)
        and isinstance(missing, list)
        and all(
            isinstance(item, str)
            and item
            in {
                "id",
                "checks",
                "category",
                "kind",
                "assessor",
                "criteria",
                "method",
                "result or evidence",
            }
            for item in missing
        )
        and missing
    ):
        raise ValueError(
            f"Correct required observation {check_id}: {', '.join(missing)}. "
            "Resubmit on this assignment."
        )


def _mcp_send(channel: str, request: object, *, timeout: int | None) -> object:
    payload = json.dumps(request).encode("utf-8") + b"\n"
    if len(payload) > _MCP_LIMIT:
        raise ValueError("Invalid tool request")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(channel)
        connection.sendall(payload)
        with connection.makefile("rb") as stream:
            line = stream.readline(_MCP_LIMIT + 1)
    if len(line) > _MCP_LIMIT or not line.endswith(b"\n"):
        raise ValueError("Invalid tool response")
    response = json.loads(line)
    if not isinstance(response, dict):
        raise ValueError("Worker request rejected; correct the assigned fields.")
    if response.get("ok") is not True:
        code = response.get("code")
        if code == "verifier_findings_missing":
            missing = response.get("missing")
            if (
                isinstance(missing, list)
                and 0 < len(missing) <= 20
                and all(
                    isinstance(item, str)
                    and re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9_-]{0,79}:)?REV-[0-9]{1,20}", item)
                    for item in missing
                )
            ):
                raise ValueError(
                    f"Add findings for {', '.join(missing)} with current evidence. "
                    "Resubmit on this assignment."
                )
            raise ValueError(
                "Add all assigned blocking Implement findings with current evidence. "
                "Resubmit on this assignment."
            )
        if code == "verifier_missing":
            missing = response.get("missing")
            if (
                isinstance(missing, list)
                and missing
                and all(
                    isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", item)
                    for item in missing
                )
            ):
                raise ValueError(
                    f"Add verifier_assessments for {', '.join(missing)} using the assigned "
                    "sources. Mark missing evidence as missing. Resubmit on this assignment."
                )
        if code == "check_scope":
            check_id = response.get("check_id")
            if isinstance(check_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", check_id):
                raise ValueError(
                    f"Check {check_id} is not assigned to this node. Resubmit on this assignment."
                )
            raise ValueError(
                "Remove checks not assigned to this node. Resubmit on this assignment."
            )
        if code == "observation_invalid":
            _reject_invalid_observation(response)
        if code == "write_missing":
            missing = response.get("missing")
            if isinstance(missing, list) and all(
                isinstance(item, str) and item in {"code", "tests", "docs"} for item in missing
            ):
                raise ValueError(
                    f"Supply current write_result evidence for {', '.join(missing)}. "
                    "Resubmit on this assignment."
                )
        if code == "finding_extra":
            raise ValueError(_finding_extra_message(response.get("missing")))
        if code == "check_fields":
            raise ValueError(_check_fields_message(response.get("missing")))
        if code == "finding_identity":
            fid = response.get("finding_id")
            fields = response.get("missing")
            if (
                isinstance(fid, str)
                and re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9_-]{0,79}:)?REV-[0-9]{1,20}", fid)
                and isinstance(fields, list)
                and len(fields) == 1
                and isinstance(fields[0], str)
                and fields[0] in {"blocking", "owner_role", "owner_node_id", "summary"}
            ):
                raise ValueError(
                    f"Restore registered {fields[0]} for finding {fid}, or omit that field. "
                    "Resubmit on this assignment."
                )
            raise ValueError(
                "Restore registered finding identity fields. Resubmit on this assignment."
            )
        if code == "finding_missing":
            fid = response.get("finding_id")
            finding = (
                f" for {fid}"
                if isinstance(fid, str) and re.fullmatch(r"REV-[0-9]{1,20}", fid)
                else ""
            )
            raise ValueError(
                f"Add finding_updates{finding} with status ready and evidence. "
                "Resubmit on this assignment."
            )
        message = (
            {
                "decision_reply": "Invalid Decision submission. Follow submission_schema.",
                "finding_blocking": "Set blocking to true or false for each new open finding.",
                "finding_evidence": "Supply evidence for each finding_updates entry.",
                "finding_id": "Use each assigned finding ID once in finding_updates.",
                "finding_owner": "Use finding_updates with status ready for this assignment's findings.",
                "invalid_assessment": "Correct the assigned report fields.",
                "invalid_attempt": (
                    "Only FAIL_CODE or FAIL_TEST can use unsuccessful_attempt. "
                    "For blockers give evidence as a string."
                ),
                "review_evidence": (
                    "Correct evidence using the assigned submission schema and valid "
                    "citations to the pinned material."
                ),
                "review_test_context": (
                    "In test_context use each operation number from test_context_submission "
                    "as a JSON string key. For each entry set relation to explained or unclear "
                    "and provide a nonempty reason."
                ),
                "review_test_reading": (
                    "Use the bound reading action read_test for changed fragments of unclear "
                    "test relations and the entire old source of deleted tests."
                ),
                "review_reply": (
                    "Check the submission schema and assigned directions and gates. Match each "
                    "gate to its direction, avoid NOT_APPLICABLE for core checks, and use valid "
                    "diff citations where required."
                ),
                "qa_effect_evidence": (
                    "Check effects against the accepted requirement_id and primary evidence. "
                    "Match each quote to the exact line on the pinned side."
                ),
                "qa_resolution_evidence": (
                    "Check resolution evidence against source_evidence_locations: use the "
                    "listed path, side and changed-line range, or another permitted current "
                    "candidate evidence kind."
                ),
                "qa_reply": (
                    "Check the QA submission schema, packet identity, verdict and applicable "
                    "findings, resolutions and evidence."
                ),
                "verifier_verdict": "Omit verdict from the Verifier report.",
                "receipt_scope": "Use receipt_ids=[] for Verifier and cite earlier evidence in verifier_assessments.",
                "write_invalid": (
                    "Use owned paths for write_result code and docs. Use scoped test paths "
                    "or assigned check IDs for tests. Choose docs or docs_current. "
                    "Keep evidence files regular and stable while submitting."
                ),
                "write_timeout": "Write evidence preflight timed out. Check that evidence files are readable and stable.",
                "write_schema": (
                    "In write_result use arrays of nonblank strings for code, tests and docs. "
                    "For docs_current supply a nonblank reason string. "
                    "Choose docs or docs_current."
                ),
            }.get(code)
            if isinstance(code, str)
            else None
        )
        if message is not None:
            raise ValueError(f"{message} Resubmit on this assignment.")
        raise ValueError("Worker request rejected; correct the assigned fields.")
    return cast(object, response["result"])


def _review_actions(review: dict[str, str]) -> list[str]:
    return (
        ["submit_review", "read_test"] if review["node"] == "reviewer-main" else ["submit_review"]
    )


def _mcp_tool_request(
    arguments: object, node: str, dispatch: str, review: dict[str, str] | None = None
) -> dict[str, object]:
    if not isinstance(arguments, dict):
        raise ValueError("Invalid tool request")
    action = arguments.get("action")
    if review is not None:
        if (
            action not in _review_actions(review)
            or set(arguments) != {"action", "value"}
            or not isinstance(arguments.get("value"), dict)
        ):
            raise ValueError("Invalid Review reply")
        operation = "review-read-test" if action == "read_test" else "review-submit"
        return {**review, "action": operation, "value": arguments["value"]}
    if action == "submit_report":
        if set(arguments) not in ({"action", "draft", "receipt_ids"}, {"action", "draft"}):
            raise ValueError("Invalid tool request")
        receipt_ids = arguments.get("receipt_ids", [])
        if not isinstance(arguments.get("draft"), dict) or not isinstance(receipt_ids, list):
            raise ValueError("Invalid tool request")
        return {"draft": arguments["draft"], "receipt_ids": receipt_ids}
    if isinstance(action, str) and action in {"read_packet", "ack_packet", "ask", "ack_answer"}:
        fields = {key: value for key, value in arguments.items() if key != "action"}
        if fields.keys() & {"node_id", "dispatch_id", "final_failure"}:
            raise ValueError("Invalid tool request")
        if action == "read_packet":
            fields.setdefault("received", None)
        if action == "ask":
            if not isinstance(fields.get("request_id"), str) or not fields["request_id"].strip():
                raise ValueError("Use a stable request_id for the question")
            fields["final_failure"] = False
        return {
            **fields,
            "action": action.replace("_", "-"),
            "node_id": node,
            "dispatch_id": dispatch,
        }
    raise ValueError("Invalid tool request")


def _mcp_tool_result(channel: str, request: dict[str, object]) -> dict[str, object]:
    try:
        value = _mcp_send(channel, request, timeout=30)
        if request.get("action") == "ask":
            poll = {
                "action": "poll-answer",
                "node_id": request["node_id"],
                "dispatch_id": request["dispatch_id"],
                "question_id": value,
            }
            while (value := _mcp_send(channel, poll, timeout=30)) is None:
                time.sleep(0.25)
    except OSError as exc:
        message = "Worker report channel is unavailable."
        if isinstance(exc, TimeoutError) and "draft" in request:
            message = (
                "Report reply timed out. Check that write evidence files are readable and stable. "
                "Resubmit on this assignment."
            )
        return {
            "content": [{"type": "text", "text": message}],
            "isError": True,
        }
    except ValueError as exc:
        return {
            "content": [{"type": "text", "text": str(exc)}],
            "isError": True,
        }
    packet_read = request.get("action") in {"read_packet", "read-packet"}
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=not packet_read)}]}


def _mcp_dispatch(
    method: object,
    params: object,
    channel: str,
    node: str,
    dispatch: str,
    schema: dict[str, object],
    instructions: str,
    review: dict[str, str] | None = None,
) -> dict[str, object]:
    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        if version not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}:
            version = "2025-06-18"
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "factory-pilot", "version": "1"},
            "instructions": instructions,
        }
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": "factory_dispatch",
                    "description": instructions,
                    "inputSchema": schema,
                },
            ],
        }
    if method == "ping":
        return {}
    if method == "tools/call":
        if not isinstance(params, dict) or params.get("name") != "factory_dispatch":
            raise ValueError("Invalid tool request")
        request = _mcp_tool_request(params.get("arguments"), node, dispatch, review)
        return _mcp_tool_result(channel, request)
    raise ValueError("Unsupported tool request")


def _mcp_stdio(channel: str, node: str, dispatch: str, review: dict[str, str] | None = None) -> int:
    schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "submit_report",
                    "read_packet",
                    "ack_packet",
                    "ask",
                    "ack_answer",
                ],
            },
            "draft": {"type": "object"},
            "receipt_ids": {"type": "array", "items": {"type": "string"}},
            "request_id": {"type": "string"},
            "chunk": {"type": "integer", "minimum": 1},
            "received": {"type": "string"},
            "materials": {"type": "string"},
            "text": {"type": "string"},
            "question_id": {"type": "string"},
            "command_id": {"type": "string"},
            "proof_file": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    instructions = (
        "Submit the typed report draft for this assigned attempt with action submit_report. "
        "The host validates the draft after verifying the private draft snapshot. "
        "In Codex the exposed tool name is mcp__factory__factory_dispatch."
    )
    if review is not None:
        schema = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": _review_actions(review)},
                "value": {"type": "object"},
            },
            "required": ["action", "value"],
            "additionalProperties": False,
        }
        instructions = "Submit the assigned Review reply with action submit_review and value."
    while line := sys.stdin.buffer.readline(_MCP_LIMIT + 1):
        if len(line) > _MCP_LIMIT or not line.endswith(b"\n"):
            return 0
        message: object = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                return 0
            if "id" not in message:
                continue
            result = _mcp_dispatch(
                message.get("method"),
                message.get("params"),
                channel,
                node,
                dispatch,
                schema,
                instructions,
                review,
            )
            response: dict[str, object] = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": result,
            }
        except ValueError, KeyError, TypeError:
            response = {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"},
            }
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
    return 0


@dataclass(frozen=True)
class MacProfile:
    control: Path
    invocation: Path
    target: Path
    draft: Path
    snapshot: Path
    socket: Path
    base_sha: str
    run_id: str
    node_id: str
    dispatch_id: str
    operation_key: str
    handle: str
    generation: int
    owns: tuple[str, ...]
    model: str
    effort: str
    codex: str
    protected: tuple[Path, ...] = ()
    review: dict[str, str] | None = None
    task_copy: tuple[TaskDispatch, WorkerTicket] | None = None
    journal_root: Path | None = None
    start_tree: str | None = None
    index_tree: str | None = None
    supplemental: tuple[str, ...] = ()
    direct: Assignment | None = None

    @property
    def address(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "node_id": self.node_id,
            "dispatch_id": self.dispatch_id,
            "operation_key": self.operation_key,
            "handle": self.handle,
            "generation": self.generation,
        }


class SnapshotRejected(ValueError):
    """The private draft changed outside the assigned ownership or base contract."""


@dataclass(frozen=True)
class PublishedCandidate:
    snapshot: Path
    entries: dict[str, dict[str, object]]
    changed_paths: list[str]


class PublicationRevoked(ValueError):
    """The attempt no longer has authority to publish into the target checkout."""


class PublicationInterrupted(ValueError):
    """The publication intent still owns unfinished target effects."""


def _git(target: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", f"safe.directory={target}", "-C", str(target), *args],
        env=env,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip() or "git failed")
    return result.stdout.decode("utf-8", errors="surrogateescape").rstrip("\r\n")


def _safe_relative(path: str) -> str:
    relative = PurePosixPath(path)
    parts = relative.parts
    if relative.is_absolute() or ".." in parts or "." in parts or not parts:
        raise SnapshotRejected(f"Unsafe repository path: {path}")
    return relative.as_posix()


def _git_entries(
    target: Path, base_sha: str, tree: str | None = None
) -> list[tuple[str, str, str, str]]:
    if target.is_symlink() or not target.is_dir():
        raise SnapshotRejected("Target workspace is not a real directory")
    if str(Path(_git(target, "rev-parse", "--show-toplevel")).resolve()) != str(target):
        raise SnapshotRejected("Target workspace is not the Git root")
    if _git(target, "rev-parse", "--verify", "HEAD") != base_sha:
        raise SnapshotRejected("Target HEAD differs from the pinned base")
    if tree is None and _git(target, "status", "--porcelain", "--untracked-files=normal"):
        raise SnapshotRejected("Target checkout is not clean")
    entries: list[tuple[str, str, str, str]] = []
    for record in _git(
        target, "--no-replace-objects", "ls-tree", "-r", "-z", tree or base_sha
    ).split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, blob = meta.split()
        if kind != "blob":
            continue
        if mode not in {"100644", "100755", "120000"}:
            raise SnapshotRejected(f"Unsupported tracked mode {mode} for {path}")
        entries.append((mode, kind, blob, _safe_relative(path)))
    return entries


def _git_blob_stream(target: Path, entries: list[tuple[str, str, str, str]]) -> bytes:
    hashes = "".join(blob + "\n" for _mode, _kind, blob, _path in entries).encode("ascii")
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            f"safe.directory={target}",
            "-C",
            str(target),
            "cat-file",
            "--batch",
        ],
        input=hashes,
        capture_output=True,
        check=False,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/nonexistent",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        },
    )
    if result.returncode != 0:
        raise SnapshotRejected("Cannot read pinned Git blobs")
    return result.stdout


def _write_git_entry(
    draft: Path,
    path: str,
    mode: str,
    file_mode: int,
    data: bytes,
    manifest: dict[str, dict[str, object]],
) -> None:
    destination = draft / path
    destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if mode == "120000":
        link = data.decode("utf-8", errors="surrogateescape")
        os.symlink(link, destination)
        manifest[path] = {
            "kind": "symlink",
            "mode": 0,
            "target": link,
            "sha256": _digest(link.encode("utf-8")),
        }
        return
    descriptor = os.open(
        destination,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        file_mode,
    )
    with os.fdopen(descriptor, "wb") as output_file:
        output_file.write(data)
        output_file.flush()
        os.fsync(output_file.fileno())
    os.chmod(destination, file_mode)
    manifest[path] = {"kind": "file", "mode": file_mode, "sha256": _digest(data)}


def _bound_git_mode(target: Path, path: str, mode: str, data: bytes) -> int:
    if any((target / parent).is_symlink() for parent in PurePosixPath(path).parents):
        raise SnapshotRejected(f"Target parent is a symlink: {path}")
    entry = _target_entry(target, path)
    expected_kind = "symlink" if mode == "120000" else "file"
    if entry is None or entry["kind"] != expected_kind or entry["sha256"] != _digest(data):
        raise SnapshotRejected(f"Target entry differs from the pinned Git tree: {path}")
    actual_mode = int(str(entry["mode"]))
    if actual_mode & 0o7000 or bool(actual_mode & stat.S_IXUSR) != (mode == "100755"):
        raise SnapshotRejected(f"Target mode differs from the pinned Git tree: {path}")
    return actual_mode


def _load_base_into_draft(
    target: Path, base_sha: str, draft: Path, *, tree: str | None = None
) -> dict[str, dict[str, object]]:
    entries = _git_entries(target, base_sha, tree)
    stream = _git_blob_stream(target, entries)
    position = 0
    manifest: dict[str, dict[str, object]] = {}
    for mode, _kind, blob, path in entries:
        newline = stream.index(b"\n", position)
        header = stream[position:newline].decode("ascii")
        position = newline + 1
        parts = header.split()
        if len(parts) != 3 or parts[0] != blob or parts[1] != "blob":
            raise SnapshotRejected("Git blob header differs from the pinned tree")
        size = int(parts[2])
        data = stream[position : position + size]
        if len(data) != size:
            raise SnapshotRejected("Git blob is truncated")
        position += size + 1
        file_mode = _bound_git_mode(target, path, mode, data)
        _write_git_entry(draft, path, mode, file_mode, data, manifest)
    verification = draft.with_name(draft.name + "-verify")
    computed: dict[str, dict[str, object]]
    try:
        computed, _ = _snapshot_copy(draft, verification)
    finally:
        if verification.is_dir() and not verification.is_symlink():
            shutil.rmtree(verification, ignore_errors=True)
    if computed != manifest:
        raise SnapshotRejected("Draft base differs from the pinned Git tree")
    return manifest


def snapshot_tree(root: Path) -> tuple[dict[str, dict[str, object]], str]:
    """Snapshot all real files and symlinks below root without following links."""
    entries: dict[str, dict[str, object]] = {}
    for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(directory)
        keep: list[str] = []
        for name in sorted(dirnames):
            path = base / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                link = os.readlink(path)
                entries[relative] = {
                    "kind": "symlink",
                    "mode": 0,
                    "target": link,
                    "sha256": _digest(link.encode("utf-8")),
                }
            else:
                keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            path = base / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                link = os.readlink(path)
                entries[relative] = {
                    "kind": "symlink",
                    "mode": 0,
                    "target": link,
                    "sha256": _digest(link.encode("utf-8")),
                }
            elif stat.S_ISREG(info.st_mode):
                data = path.read_bytes()
                entries[relative] = {"kind": "file", "mode": mode, "sha256": _digest(data)}
            else:
                raise ValueError(f"Unsupported snapshot entry: {relative}")
    return entries, _digest_json(entries)


def _owns(path: str, owns: tuple[str, ...]) -> bool:
    normalized = unicodedata.normalize("NFC", path).casefold()
    if (
        normalized == ".factory"
        or normalized.startswith(".factory/")
        or normalized == ".git"
        or normalized.startswith(".git/")
    ):
        return False
    for owned in owns:
        cleaned = unicodedata.normalize("NFC", owned).strip("/").casefold()
        if not cleaned:
            continue
        if normalized == cleaned or normalized.startswith(cleaned + "/"):
            return True
    return False


def _changes(
    base: dict[str, dict[str, object]],
    snapshot: dict[str, dict[str, object]],
    owns: tuple[str, ...],
) -> list[str]:
    changed = sorted(
        path for path in base.keys() | snapshot.keys() if base.get(path) != snapshot.get(path)
    )
    violations = [path for path in changed if not _owns(path, owns)]
    if violations:
        raise SnapshotRejected("Ownership violation: " + ", ".join(violations))
    symlinks = [
        path
        for path in changed
        if (snapshot.get(path) or base.get(path) or {}).get("kind") == "symlink"
    ]
    if symlinks:
        raise SnapshotRejected("Symlink changes are not accepted: " + ", ".join(symlinks))
    return changed


def _address_matches(result: dict[str, object], address: dict[str, object]) -> bool:
    return result.get("address") == address


def _result_path(invocation: Path) -> Path:
    return invocation / "result.json"


def _identified(process: object) -> bool:
    return (
        isinstance(process, dict)
        and type(process.get("pid")) is int
        and process["pid"] > 0
        and isinstance(process.get("started"), str)
        and bool(process["started"])
    )


def _turn_failed(invocation: Path, address: dict[str, object]) -> bool:
    """Read a bound failure observed on the original pipe, before cessation."""
    failure = _read_json(invocation / "turn-failed.json")
    started = _read_json(invocation / "started.json")
    helper = _read_json(invocation / "helper.json")
    return (
        _identified(started)
        and _identified(helper)
        and failure == {"address": address, "started": started, "helper": helper}
    )


def read_result(invocation: Path, address: dict[str, object]) -> dict[str, object] | None:
    raw = _read_json(_result_path(invocation))
    if not isinstance(raw, dict):
        return None
    raw = cast(dict[str, object], raw)
    proof = raw.get("proof_id")
    body = {key: value for key, value in raw.items() if key != "proof_id"}
    if (
        not isinstance(proof, str)
        or proof != _digest_json(body)
        or raw.get("schema") not in (2, 3)
        or not _address_matches(raw, address)
        or raw.get("ended") is not True
    ):
        return None
    status = raw.get("status")
    if status not in {"completed", "failed", "not_started"}:
        return None
    helper = raw.get("helper")
    if not _identified(helper) or _read_json(invocation / "helper.json") != helper:
        return None
    request = _read_json(invocation / "request.json")
    if (raw["schema"] == 3) != (isinstance(request, dict) and "pydantic" in request):
        return None
    if raw["schema"] == 3:
        from factory.isolated_runs.pydantic_worker.evidence import valid_result

        return raw if valid_result(invocation, address, request, raw) else None
    if status == "not_started":
        if (
            raw.get("started") is not None
            or raw.get("exit_code") is not None
            or not isinstance(raw.get("protocol_error"), str)
            or not str(raw["protocol_error"]).startswith("spawn_failed: ")
            or (invocation / "started.json").exists()
            or (invocation / "started.json").is_symlink()
        ):
            return None
        return raw
    started = raw.get("started")
    recorded_start = _read_json(invocation / "started.json")
    if (
        raw.get("channel_eof") is not True
        or type(raw.get("exit_code")) is not int
        or not isinstance(started, dict)
        or not _identified(started)
        or not isinstance(recorded_start, dict)
        or recorded_start != {**started, "argv": raw.get("argv")}
    ):
        return None
    if status == "completed" and not (
        raw.get("exit_code") == 0
        and raw.get("input_complete") is True
        and raw.get("input_error") is None
        and raw.get("protocol_error") is None
        and raw.get("thread_started") is True
        and isinstance(raw.get("thread_id"), str)
        and bool(raw.get("thread_id"))
        and raw.get("turn_started") == 1
        and raw.get("turn_completed") == 1
        and isinstance(raw.get("snapshot"), dict)
        and not _turn_failed(invocation, address)
    ):
        return None
    return raw


def _invocation_path(control: Path, dispatch_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", dispatch_id):
        raise ValueError("Invalid dispatch identity")
    return control / "macos" / dispatch_id


def _socket_path(run_id: str, dispatch_id: str) -> Path:
    if not re.fullmatch(r"run-[0-9a-f]{12}", run_id) or not re.fullmatch(
        r"[0-9a-f]{32}", dispatch_id
    ):
        raise ValueError("Invalid socket address")
    root = Path("/tmp") / f"{_SOCKET_ROOT}-{os.getuid()}"
    for directory in (root, root / run_id):
        if directory.is_symlink():
            raise ValueError("Unsafe macOS worker socket directory")
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("macOS worker socket directory is not private")
    return root / run_id / f"{dispatch_id}.sock"


def _draft_path(target: Path, run_id: str, dispatch_id: str) -> Path:
    root = target.parent / f".{target.name}{_DRAFT_SUFFIX}"
    if root.is_symlink():
        raise ValueError("Unsafe macOS draft root")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("macOS draft root is not private")
    run_root = root / run_id
    if run_root.is_symlink():
        raise ValueError("Unsafe macOS run draft directory")
    run_root.mkdir(mode=0o700, exist_ok=True)
    info = run_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("macOS run draft directory is not private")
    return run_root / dispatch_id


def _permission_value(
    draft: Path, target: Path, protected: tuple[Path, ...] = (), *, reader: bool = False
) -> str:
    entries = {
        draft: "read" if reader else "write",
        target: "read",
    }
    denied = [draft / ".factory", target / ".factory", target / ".git", Path.home() / ".codex"]
    denied.extend(protected)
    if custom := os.environ.get("CODEX_HOME"):
        denied.append(Path(custom).absolute())
    for path in denied:
        resolved = path.resolve()
        if draft.is_relative_to(resolved):
            raise ValueError("macOS draft overlaps protected state")
        entries[path] = "deny"
        entries[resolved] = "deny"
    filesystem = ", ".join(
        f"{json.dumps(str(path))}={json.dumps(value)}" for path, value in entries.items()
    )
    return f'{{extends=":workspace", filesystem={{{filesystem}}}}}'


def validate_native_codex_profile(
    profile: Mapping[str, object], model: Mapping[str, object]
) -> tuple[str, str]:
    if (
        profile.get("runner") != "native"
        or profile.get("harness") != "codex"
        or profile.get("enforcement") != "instructions"
    ):
        raise ValueError("Native Local route requires native Codex profiles with instructions")
    model_id = model.get("id")
    effort = model.get("effort")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("Native Local route requires an explicit Codex model ID")
    if not isinstance(effort, str) or not effort.strip():
        raise ValueError("Native Local route requires an explicit Codex effort")
    return model_id, effort


def codex_executable(*, path: str | None = None) -> str:
    found = shutil.which("codex", path=path)
    if found is None:
        raise ValueError("Installed Codex executable is unavailable")
    executable = str(Path(found).resolve())
    try:
        result = subprocess.run(
            [executable, "--version"],
            env=_minimal_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Installed Codex executable is unavailable") from exc
    if result.returncode != 0 or result.stdout.strip() not in _CODEX_VERSIONS:
        raise ValueError("Installed Codex version differs from the qualified version")
    return executable


def check_direct_providers(providers: set[Provider], *, search_path: str | None = None) -> None:
    """Check the Local workspace once and each selected account once per launch."""
    from factory.isolated_runs.pydantic_worker.policy import check_login
    from factory.isolated_runs.pydantic_worker.workspace import check_workspace

    check_workspace(search_path)
    for provider in sorted(providers):
        check_login(provider, search_path)


def validate_native_local_routes(
    graph: Mapping[str, object],
    config: Mapping[str, object],
    *,
    platform: str | None = None,
    search_path: str | None = None,
    probe_direct: bool = False,
) -> str | None:
    """Validate routes. Probe SDK accounts only at a physical launch boundary."""
    if (platform or sys.platform) not in {"darwin", "linux"}:
        raise ValueError("Native Local route is unavailable on this platform")
    implement = config.get("implement", {})
    if not isinstance(implement, dict):
        raise ValueError("Invalid Local Implement settings")
    agents = graph.get("agents")
    profiles = config.get("profiles")
    models = config.get("models")
    if (
        not isinstance(agents, dict)
        or not agents
        or not isinstance(profiles, dict)
        or not isinstance(models, dict)
    ):
        raise ValueError("Invalid Local route configuration")
    checked: set[str] = set()
    pending: set[str] = set()
    requires_codex = False
    direct_providers: set[Provider] = set()
    for agent in agents.values():
        if not isinstance(agent, dict) or not isinstance(agent.get("profile"), str):
            raise ValueError("Invalid Local route agent")
        pending.add(str(agent["profile"]))
    defaults = config.get("_defaults")
    if (
        implement.get("review_launch", "auto") == "auto"
        and isinstance(defaults, dict)
        and "verifier" in defaults
    ):
        for role in ("reviewer", "judge"):
            selected = defaults.get(role)
            if not isinstance(selected, str):
                raise ValueError(f"Configure a default {role} for automatic Local Code Review")
            pending.add(selected)
    while pending:
        profile_id = min(pending)
        pending.remove(profile_id)
        if profile_id in checked:
            continue
        profile = profiles.get(profile_id)
        if not isinstance(profile, dict):
            raise ValueError(f"Unknown Local worker profile: {profile_id}")
        model = models.get(profile.get("model"))
        if not isinstance(model, dict):
            raise ValueError(f"Unknown Local model alias: {profile.get('model')}")
        if profile.get("runner") == "pydantic":
            from factory.isolated_runs.pydantic_worker.policy import validate_profile

            direct_providers.add(validate_profile(profile, model).provider)
        else:
            requires_codex = True
            validate_native_codex_profile(
                cast(Mapping[str, object], profile), cast(Mapping[str, object], model)
            )
        checked.add(profile_id)
        escalation = profile.get("escalation")
        if (
            isinstance(escalation, dict)
            and isinstance(escalation.get("to"), str)
            and escalation["to"] != "human"
        ):
            pending.add(escalation["to"])
    if direct_providers and probe_direct:
        check_direct_providers(direct_providers, search_path=search_path)
    if not requires_codex:
        return None
    return codex_executable() if search_path is None else codex_executable(path=search_path)


def validate_binding_checkout(
    root: Path, binding: Binding, *, task: TaskDispatch | None = None
) -> None:
    from factory.runtime.graph_inputs import load_run_intake
    from factory.runtime.workflow_config import load_config
    from factory.runtime.workflow_core import require

    if sys.platform not in {"darwin", "linux"}:
        raise ValueError("Native Local route is unavailable on this platform")
    require(os.geteuid() > 0, "Native Local route requires an unprivileged user")
    if binding.mode not in {"shared", "worktree"}:
        raise ValueError("Native Local route supports Shared and managed Worktree only")
    require(binding.native_local, "Native Local requires its original bound Runtime route")
    frozen = binding.intake
    require(frozen is not None, "Native Local route needs a frozen intake")
    require(binding.base_sha is not None, "Native Local route needs the pinned base")
    if task is not None:
        require(
            binding.mode == "worktree"
            and binding.local_generation is not None
            and root == task.grant.checkout.root.directory
            and root != Path(binding.workspace),
            "Workspace differs from the granted task checkout",
        )
        task.grant.verify()
        return
    require(Path(binding.workspace) == root, "Workspace differs from binding")
    assert frozen is not None
    config = load_config(root / binding.config_path)
    graph = load_run_intake(root, binding.config_path, frozen)
    executable = validate_native_local_routes(graph, config, probe_direct=True)
    if executable is not None:
        check_codex_login(executable, root)


def _minimal_environment() -> dict[str, str]:
    environment: dict[str, str] = {}
    for key in (
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "CODEX_HOME",
        "SHELL",
    ):
        if value := os.environ.get(key):
            environment[key] = value
    environment["PATH"] = os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    environment.setdefault("SHELL", "/bin/zsh" if sys.platform == "darwin" else "/bin/sh")
    environment["NO_COLOR"] = "1"
    return environment


def check_codex_login(executable: str, root: Path, *, path: str | None = None) -> None:
    """Read the selected native client's login status without a model request."""
    env = _minimal_environment()
    if path is not None:
        env["PATH"] = path
    try:
        result = subprocess.run(
            [executable, "login", "status"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Could not read the selected Codex login status") from exc
    if result.returncode != 0:
        raise ValueError("Codex login is unavailable for the selected native route")


def _codex_argv(profile: MacProfile) -> list[str]:
    if not profile.codex:
        raise ValueError("No prepared Codex executable for this attempt")
    profile_value = _permission_value(
        profile.draft,
        profile.target,
        (profile.control, *profile.protected),
        reader=profile.review is not None,
    )
    mcp_args = [
        "-I",
        str(Path(__file__).resolve()),
        "--mcp-stdio",
        str(profile.socket),
        profile.node_id,
        profile.dispatch_id,
    ]
    if profile.review is not None:
        mcp_args.append(_canonical(profile.review))
    return [
        profile.codex,
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--json",
        "--model",
        profile.model,
        "-c",
        f"model_reasoning_effort={json.dumps(profile.effort)}",
        "-c",
        'approval_policy="never"',
        "-c",
        f"default_permissions={json.dumps(_PERMISSION_PROFILE)}",
        "-c",
        f"permissions.{_PERMISSION_PROFILE}={profile_value}",
        "-c",
        f"mcp_servers.factory.command={json.dumps(sys.executable)}",
        "-c",
        f"mcp_servers.factory.args={json.dumps(mcp_args)}",
        # Keep approval_policy=never; only the assignment-scoped report tool is pre-approved.
        "-c",
        f"mcp_servers.factory.tools.factory_dispatch.approval_mode={json.dumps('approve')}",
        "-C",
        str(profile.draft),
        "-",
    ]


def _prompt_bytes(packet: bytes, profile: MacProfile) -> bytes:
    if profile.review is not None:
        return packet + (
            b"\n\nInspect the read-only draft. Trace suspected defects through called code. "
            b"Use packet sources, diff and receipts. Do not rerun checks or write files, even caches. "
            b"Submit via factory_dispatch with action submit_review and value. "
            b"The host applies your reply only after exit and snapshot verification.\n"
        )
    boundary = (
        "Edit only owned paths. Leave no caches. Do not run tests, builds or analyzers here. "
        "The engine runs project checks after handoff, including those required by AGENTS.md. "
        if profile.owns
        else "The draft is read-only. "
    )
    wrapper = (
        "\n\n## Native Local draft\n\n"
        f"Work relative to `{profile.draft}` (no Git metadata). "
        f"{boundary}"
        f"Never write to the authoritative workspace `{profile.target}`, `.git`, `.factory`, "
        "other drafts, coordinator state or receipts. "
        "Use mcp__factory__factory_dispatch with action submit_report, draft and receipt_ids "
        "from this node only ([] if none). After exit the host verifies the invocation "
        "and snapshot before applying changes and confirming the pending ID.\n"
    )
    return packet + wrapper.encode("utf-8")


def profile_for(
    *,
    control: Path,
    state: State,
    binding: Binding,
    node_id: str,
    dispatch_id: str,
    handle: str,
    generation: int,
    operation_key: str,
    codex: str = "",
    review: ManagedReviewJob | None = None,
    review_submission: str | None = None,
) -> MacProfile:
    from factory.locations import physical_checkout
    from factory.runtime.commands.boundary import state_paths
    from factory.runtime.contracts import agent_key
    from factory.runtime.workflow_core import require

    config = state["config"]
    if review is None:
        graph = state["graph"]
        node = next((item for item in graph["nodes"] if item["id"] == node_id), None)
        require(node is not None, "Unknown macOS node")
        assert node is not None
        profile_id = graph["agents"][agent_key(node)]["profile"]
        owns = tuple(node.get("owns", []))
        reply = None
    else:
        profile_id = config["_defaults"][review.role]
        owns = ()
        assert review_submission is not None
        reply = {
            "review_id": review.review_id,
            "node": review.node,
            "dispatch": review.dispatch,
            "handle": review.handle,
            "submission": review_submission,
        }
    profile = config["profiles"][profile_id]
    model = config["models"][profile["model"]]
    direct = None
    effort: str
    if profile["runner"] == "pydantic":
        from factory.isolated_runs.pydantic_worker.policy import (
            Assignment,
            validate_profile,
        )
        from factory.runtime.reports.finish_requirements import verification_check_ids

        direct_route = validate_profile(profile, model)
        require(review is None, "Pydantic cannot accept a Review assignment")
        assert node is not None
        task = state["graph"]["tasks"][node["task"]]
        direct = Assignment.model_validate(
            {
                "harness": profile["harness"],
                "route": direct_route,
                "owned": list(owns),
                "tests": [*task["scope"], *verification_check_ids(task["required_checks"])],
                "source_hash": state["graph"]["sources"][task["source"]]["hash"],
            }
        )
        model_id, effort = direct_route.id, direct_route.effort
    else:
        model_id, effort = validate_native_codex_profile(dict(profile), dict(model))
    target = Path(state["workspace"]).resolve()
    journal_root = target
    task_copy = None
    start_tree = None
    index_tree = None
    supplemental: tuple[str, ...] = ()
    if state.get("parallel_worktree"):
        from factory.database.sqlite.isolated_run_registry import Registry
        from factory.isolated_runs import task_result
        from factory.isolated_runs.binding import task_ticket

        run = Registry(journal_root).get(state["run_id"])
        base = task_result.task_base(run)
        progress = task_result.read_progress(control, run)
        start_tree, index_tree = progress.tree, base.tree
        supplemental = tuple(item.path for item in base.supplemental)
        if owns:
            task_copy = task_ticket(control, binding, dispatch_id)
            require(task_copy is not None, "Writer lacks its bound task checkout")
            assert task_copy is not None
            instruction, _ = task_copy
            require(
                (instruction.node, instruction.generation, instruction.operation_key)
                == (node_id, generation, operation_key),
                "macOS task profile belongs to another operation",
            )
            prepared = task_result.verify_dispatch(control, run, state, instruction, dispatch_id)
            target = prepared.grant.checkout.root.directory
            start_tree = progress.latest_task_tree(instruction.task)
            index_tree = prepared.issued.tree
    checkout = physical_checkout(target)
    require(binding.base_sha is not None, "macOS route needs the pinned base")
    assert binding.base_sha is not None
    invocation = _invocation_path(control, dispatch_id)
    return MacProfile(
        control=control,
        invocation=invocation,
        target=target,
        draft=_draft_path(target, state["run_id"], dispatch_id),
        snapshot=invocation / "snapshot",
        socket=_socket_path(state["run_id"], dispatch_id),
        base_sha=binding.base_sha,
        run_id=state["run_id"],
        node_id=node_id,
        dispatch_id=dispatch_id,
        operation_key=operation_key,
        handle=handle,
        generation=generation,
        owns=owns,
        model=model_id,
        effort=effort,
        codex=codex,
        protected=(
            checkout.git_dir.directory,
            checkout.common_dir.directory,
            *state_paths(journal_root),
        ),
        review=reply,
        task_copy=task_copy,
        journal_root=journal_root,
        start_tree=start_tree,
        index_tree=index_tree,
        supplemental=supplemental,
        direct=direct,
    )


def _has_launch_receipt(invocation: Path) -> bool:
    return any(
        os.path.lexists(invocation / name)
        for name in ("helper.json", "started.json", "result.json")
    )


def review_launch_recorded(directory: Path, dispatch: str) -> bool:
    return _has_launch_receipt(_invocation_path(directory, dispatch))


def prepare_invocation(
    profile: MacProfile,
    packet: bytes,
    *,
    candidate: PublishedCandidate | None = None,
) -> None:
    from factory.runtime.workflow_core import require

    invocation = profile.invocation
    invocation.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = invocation.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
        "macOS invocation directory is not private",
    )
    if _has_launch_receipt(invocation):
        raise PublicationRevoked("macOS invocation already has a start or result receipt")
    intent_path = invocation / "intent.json"
    base_path = invocation / "base.json"
    prompt_path = invocation / "prompt.md"
    request_path = invocation / "request.json"
    if intent_path.exists():
        intent = _read_json(intent_path)
        if not isinstance(intent, dict) or intent.get("address") != profile.address:
            raise PublicationRevoked("macOS invocation intent belongs to another attempt")
        if not base_path.is_file() or not prompt_path.is_file():
            raise PublicationRevoked("macOS invocation intent is incomplete")
        return
    if profile.draft.exists() or profile.draft.is_symlink():
        raise PublicationRevoked("macOS draft already exists without an intent")
    if candidate is None:
        profile.draft.mkdir(mode=0o700, parents=False)
        base = _load_base_into_draft(
            profile.target, profile.base_sha, profile.draft, tree=profile.start_tree
        )
        if profile.start_tree is not None:
            for name in profile.supplemental:
                source = profile.target / name
                destination = profile.draft / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                require(source.is_file() and not source.is_symlink(), "Task input changed")
                shutil.copy2(source, destination)
            base, _ = snapshot_tree(profile.draft)
    else:
        file_modes = {
            path: int(str(entry["mode"]))
            for path, entry in candidate.entries.items()
            if entry["kind"] == "file"
        }
        base, _ = _snapshot_copy(candidate.snapshot, profile.draft, file_modes=file_modes)
        if base != candidate.entries:
            raise SnapshotRejected("Verified writer snapshot changed while preparing the draft")
    base_digest = _digest_json(base)
    _atomic_json(
        base_path,
        {
            "entries": base,
            "manifest_sha256": base_digest,
            "previous_paths": candidate.changed_paths
            if candidate is not None
            else (
                _git(
                    profile.target,
                    "diff",
                    "--name-only",
                    "-z",
                    profile.index_tree,
                    profile.start_tree,
                )
                .rstrip("\0")
                .split("\0")
                if profile.index_tree is not None
                and profile.start_tree != profile.index_tree
                and profile.start_tree is not None
                else []
            )
            + list(profile.supplemental),
        },
    )
    if profile.start_tree is not None:
        _validate_apply_target(profile, base, base, [], resumed=False)
    prompt = packet if profile.direct else _prompt_bytes(packet, profile)
    _atomic_write(prompt_path, prompt)
    argv = _helper_command(request_path) if profile.direct else _codex_argv(profile)
    request: dict[str, object] = {
        "address": profile.address,
        "control": str(profile.control),
        "invocation": str(invocation),
        "draft": str(profile.draft),
        "snapshot": str(profile.snapshot),
        "prompt": {"path": str(prompt_path), "sha256": _digest(prompt)},
        "argv": argv,
        "environment": _minimal_environment(),
    }
    if profile.direct:
        request["pydantic"] = profile.direct.model_dump()
        request["controller_pid"] = os.getpid()
    _atomic_json(request_path, request)
    _atomic_json(
        intent_path,
        {
            "address": profile.address,
            "target": str(profile.target),
            "draft": str(profile.draft),
            "base_sha": profile.base_sha,
            "snapshot_sha256": None,
            "request_sha256": _digest_json(request),
        },
    )


def spawn_helper(profile: MacProfile) -> subprocess.Popen[bytes]:
    return _spawn_helper(profile.invocation, direct=profile.direct)


def _helper_command(request_path: Path) -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), "--invoke", str(request_path)]


def _spawn_helper(invocation: Path, *, direct: Assignment | None = None) -> subprocess.Popen[bytes]:
    request_path = invocation / "request.json"
    helper_log = invocation / "helper.log"
    from contextlib import ExitStack

    with ExitStack() as files:
        errors = files.enter_context(helper_log.open("ab"))
        environment = _minimal_environment()
        stdin = subprocess.DEVNULL
        if direct is not None and direct.route.provider == "openrouter":
            key = os.environ.get("OPENROUTER_API_KEY", "").strip().encode()
            if not key or len(key) > 4096:
                raise OSError("Pydantic controller credential unavailable")
            stdin, send = os.pipe()
            files.callback(os.close, stdin)
            with os.fdopen(send, "wb") as pipe:
                pipe.write(key)
        if direct is not None:
            environment.update(
                PYDANTIC_AI_NO_BANNER="1",
                PYDANTIC_AI_NO_VERSION_CHECK="1",
            )
        return subprocess.Popen(
            _helper_command(request_path),
            cwd=str(invocation),
            env=environment,
            stdin=stdin,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            close_fds=True,
            start_new_session=True,
        )


def teacher_capture(
    invocation: Path,
    address: dict[str, object],
    prompt: bytes,
    model: str,
    effort: str,
    prepare: Callable[[], str],
    bind: Callable[[str], None],
) -> dict[str, object] | None:
    """Run or inspect one previously reserved, read-only Teacher invocation."""
    from contextlib import nullcontext

    from factory.isolated_runs.local_attempt import run_attempt
    from factory.runtime.workflow_core import require

    request = invocation / "request.json"
    require(not invocation.is_symlink() and not request.is_symlink(), "Unsafe Teacher invocation")
    if not request.exists():
        codex = prepare()
        invocation.mkdir(mode=0o700, parents=True, exist_ok=True)
        draft = invocation / "input"
        require(not draft.is_symlink(), "Unsafe Teacher input directory")
        draft.mkdir(mode=0o700, exist_ok=True)
        # This file is both the complete input and the boundary after which the
        # worker may already have started. Publish them in one durable step.
        _atomic_json(
            request,
            {
                "address": address,
                "invocation": str(invocation),
                "draft": str(draft),
                "snapshot": str(invocation / "snapshot"),
                "prompt": {"text": prompt.decode("utf-8"), "sha256": _digest(prompt)},
                "argv": [
                    codex,
                    "exec",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--sandbox",
                    "read-only",
                    "--json",
                    "--model",
                    model,
                    "-c",
                    f"model_reasoning_effort={json.dumps(effort)}",
                    "-c",
                    'approval_policy="never"',
                    "-",
                ],
                "environment": _minimal_environment(),
                "capture": True,
            },
            create_only=True,
        )

        def observe(child: subprocess.Popen[bytes]) -> None:
            try:
                if started := process_started(child.pid):
                    bind(f"{child.pid}:{started}")
            finally:
                child.wait()

        run_attempt(ingress=nullcontext(), start=lambda: _spawn_helper(invocation), observe=observe)
    else:
        helper = _read_json(invocation / "helper.json")
        if _identified(helper):
            assert isinstance(helper, dict)
            pid, started = int(helper["pid"]), str(helper["started"])
            if verify_process_identity(pid, started):
                bind(f"{pid}:{started}")
                while (
                    verify_process_identity(pid, started) and not _result_path(invocation).is_file()
                ):
                    time.sleep(0.1)
    result = read_result(invocation, address)
    if result is None:
        return None
    helper = cast(dict[str, object], result["helper"])
    bind(f"{helper['pid']}:{helper['started']}")
    if result["status"] == "completed":
        snapshot = cast(dict[str, object], result["snapshot"])
        if snapshot.get("manifest_sha256") != _digest_json({}):
            return {**result, "capture_error": "Teacher input was modified"}
    return result


def _verify_result(profile: MacProfile) -> dict[str, object] | None:
    return read_result(profile.invocation, profile.address)


def _verify_snapshot(
    profile: MacProfile, result: dict[str, object]
) -> tuple[dict[str, dict[str, object]], str, list[str]]:
    info = result.get("snapshot")
    if not isinstance(info, dict):
        raise SnapshotRejected("Worker result has no verified snapshot")
    if info.get("path") != str(profile.snapshot):
        raise SnapshotRejected("Worker snapshot path differs from the attempt")
    if not profile.snapshot.is_dir() or profile.snapshot.is_symlink():
        raise SnapshotRejected("Worker snapshot is unavailable")
    manifest, digest = snapshot_tree(profile.snapshot)
    manifest_file = profile.invocation / "snapshot-manifest.json"
    saved = _read_json(manifest_file)
    if saved != manifest or digest != info.get("manifest_sha256"):
        raise SnapshotRejected("Worker snapshot manifest changed")
    base = _base_entries(profile)
    changed = _changes(base, manifest, profile.owns)
    return manifest, digest, changed


def _base_entries(profile: MacProfile) -> dict[str, dict[str, object]]:
    base_info = _read_json(profile.invocation / "base.json")
    if (
        not isinstance(base_info, dict)
        or not isinstance(base_info.get("entries"), dict)
        or base_info.get("manifest_sha256") != _digest_json(base_info["entries"])
    ):
        raise SnapshotRejected("Worker base snapshot is unavailable")
    return cast(dict[str, dict[str, object]], base_info["entries"])


def _has_revocation(profile: MacProfile) -> bool:
    for path in (profile.invocation / "revoked.json", profile.control / "stop.json"):
        if path.exists() or path.is_symlink():
            return True
    return False


def revoke_attempt(profile: MacProfile, reason: str) -> None:
    path = profile.invocation / "revoked.json"
    if path.is_symlink():
        raise ValueError("Invalid revocation receipt")
    if path.exists():
        existing = _read_json(path)
        if not isinstance(existing, dict) or existing.get("address") != profile.address:
            raise ValueError("Conflicting revocation receipt")
        return
    value = {"address": profile.address, "reason": reason, "at": time.time()}
    _atomic_json(path, value, create_only=True)


def _check_publication(ledger: Ledger, profile: MacProfile, binding: Binding) -> None:
    from factory.isolated_runs.binding import read_binding
    from factory.runtime.contracts import agent_key

    if _has_revocation(profile):
        raise PublicationRevoked("macOS attempt publication was revoked")
    if read_binding(profile.control) != binding:
        raise PublicationRevoked("macOS attempt binding changed")
    state = ledger.read()
    if state["run_id"] != profile.run_id:
        raise PublicationRevoked("macOS run changed")
    graph = state["graph"]
    node = next((item for item in graph["nodes"] if item["id"] == profile.node_id), None)
    if node is None:
        raise PublicationRevoked("macOS node changed")
    attempt = state["nodes"][profile.node_id]
    epoch = state.get("epochs", {}).get(agent_key(node), 0)
    requested = any(
        event.get("event") == "transport_requested"
        and event.get("node") == profile.node_id
        and event.get("dispatch_id") == profile.dispatch_id
        and event.get("operation") == "prompt"
        and event.get("session") == profile.handle
        and event.get("operation_key") == profile.operation_key
        for event in state["events"]
    )
    if not (
        attempt.get("dispatch_id") == profile.dispatch_id
        and attempt.get("handle") == profile.handle
        and attempt.get("prompt_submitted") is True
        and attempt.get("status") in {"running", "unknown"}
        and epoch == profile.generation
        and requested
    ):
        raise PublicationRevoked("macOS generation is no longer allowed to publish")


def _target_entry(target: Path, path: str) -> dict[str, object] | None:
    destination = target / path
    try:
        info = destination.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        link = os.readlink(destination)
        return {"kind": "symlink", "mode": 0, "target": link, "sha256": _digest(link.encode())}
    if stat.S_ISREG(info.st_mode):
        return {"kind": "file", "mode": mode, "sha256": _digest(destination.read_bytes())}
    raise SnapshotRejected(f"Target entry is not a file or symlink: {path}")


def _apply_path(
    profile: MacProfile,
    path: str,
    expected: dict[str, object] | None,
    *,
    source: Path | None = None,
) -> None:
    _safe_relative(path)
    parts = PurePosixPath(path).parts
    current = profile.target
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SnapshotRejected(f"Target parent is a symlink: {path}")
        current.mkdir(mode=0o755, exist_ok=True)
    destination = profile.target / path
    if expected is None:
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.exists():
            raise SnapshotRejected(f"Target deletion is not a file: {path}")
        return
    if expected.get("kind") != "file":
        raise SnapshotRejected(f"Unsupported snapshot entry: {path}")
    data = ((source or profile.snapshot) / path).read_bytes()
    if _digest(data) != expected.get("sha256"):
        raise SnapshotRejected(f"Snapshot bytes changed before apply: {path}")
    # The protected publication intent owns this slot. A dead publisher can
    # leave it populated without adding an untracked file to the target tree.
    staging = profile.invocation / _PUBLICATION_STAGE
    _atomic_write(staging, data, mode=int(str(expected["mode"])))
    os.replace(staging, destination)
    try:
        parent = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _verify_target_entries(
    target: Path, base: dict[str, dict[str, object]], snapshot: dict[str, dict[str, object]]
) -> None:
    for path in sorted(base.keys() | snapshot.keys()):
        expected = snapshot.get(path)
        actual = _target_entry(target, path)
        if expected is None:
            if actual is not None:
                raise SnapshotRejected(f"Target retained a deleted path: {path}")
        elif actual != expected:
            raise SnapshotRejected(f"Target bytes differ after apply: {path}")


def _apply_changes(
    profile: MacProfile,
    snapshot: dict[str, dict[str, object]],
    base: dict[str, dict[str, object]],
    changed: list[str],
) -> None:
    for path in changed:
        current = _target_entry(profile.target, path)
        if current != snapshot.get(path):
            if current != base.get(path):
                raise SnapshotRejected(
                    f"Target edits conflict with interrupted publication: {path}"
                )
            _apply_path(profile, path, snapshot.get(path))
    _verify_target_entries(profile.target, base, snapshot)


def _validate_apply_target(
    profile: MacProfile,
    base: dict[str, dict[str, object]],
    snapshot: dict[str, dict[str, object]],
    changed: list[str],
    *,
    resumed: bool,
) -> None:
    target = profile.target
    if (
        target.is_symlink()
        or not target.is_dir()
        or str(Path(_git(target, "rev-parse", "--show-toplevel")).resolve()) != str(target)
        or _git(target, "rev-parse", "--verify", "HEAD") != profile.base_sha
    ):
        raise SnapshotRejected("Target checkout changed since the pinned base")
    previous_paths = _previous_paths(profile)
    if not resumed:
        paths = base.keys() | snapshot.keys()
        for path in paths:
            if any(parent.as_posix() in paths for parent in PurePosixPath(path).parents):
                raise SnapshotRejected(f"File and directory replacement is unsupported: {path}")
    dirty = set(_git(target, "ls-files", "-z", "-m", "-d", "-o", "--exclude-standard").split("\0"))
    dirty.discard("")
    changed_set = set(changed) if resumed else set()
    if dirty.difference(previous_paths | changed_set) or _git(
        target, "diff", "--cached", "--name-only", profile.index_tree or profile.base_sha
    ):
        raise SnapshotRejected("Target contains changes outside the interrupted publication")
    for path in sorted(base.keys() | snapshot.keys() | previous_paths):
        if any((target / parent).is_symlink() for parent in PurePosixPath(path).parents):
            raise SnapshotRejected(f"Target parent is a symlink: {path}")
        current = _target_entry(target, path)
        if current != base.get(path) and (path not in changed_set or current != snapshot.get(path)):
            raise SnapshotRejected(f"Target edits conflict with interrupted publication: {path}")


def _previous_paths(profile: MacProfile) -> set[str]:
    info = _read_json(profile.invocation / "base.json")
    if not isinstance(info, dict):
        raise SnapshotRejected("Worker base snapshot is unavailable")
    paths = info.get("previous_paths", [])
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise SnapshotRejected("Worker base has invalid prior paths")
    return {_safe_relative(path) for path in paths}


def _validate_publication_staging(
    profile: MacProfile, changed: list[str], *, resumed: bool
) -> None:
    staging = profile.invocation / _PUBLICATION_STAGE
    if staging.is_symlink() or (staging.exists() and (not resumed or not staging.is_file())):
        raise SnapshotRejected("Conflicting macOS publication staging file")
    device = profile.invocation.stat().st_dev
    for path in changed:
        parent = (profile.target / path).parent
        while not parent.exists():
            parent = parent.parent
        if parent.stat().st_dev != device:
            raise SnapshotRejected(f"Target is on another filesystem: {path}")


def _publication_paths(profile: MacProfile) -> tuple[Path, Path, Path]:
    return (
        profile.invocation / "publication.json",
        profile.invocation / "publication-base",
        profile.invocation / "applied.json",
    )


def _publication_data(
    profile: MacProfile, result: dict[str, object]
) -> tuple[
    dict[str, dict[str, object]], dict[str, dict[str, object]], list[str], dict[str, object]
]:
    snapshot, digest, changed = _verify_snapshot(profile, result)
    base = _base_entries(profile)
    # The receipt binds observed modes. Publication keeps the existing file's permissions
    # even when an editor saved by replacing the draft inode with a different mode.
    for path in changed:
        entry = snapshot.get(path)
        if entry is None:
            continue
        mode = int(str(entry["mode"]))
        if mode & 0o7000:
            raise SnapshotRejected(f"Draft file has special permissions: {path}")
        original = base.get(path)
        if original is not None:
            old_mode = int(str(original["mode"]))
            snapshot[path] = {**entry, "mode": (old_mode & ~stat.S_IXUSR) | (mode & stat.S_IXUSR)}
    changed = [path for path in changed if snapshot.get(path) != base.get(path)]
    intent = {
        "address": profile.address,
        "base_sha": profile.base_sha,
        "target": str(profile.target),
        "proof_id": result["proof_id"],
        "snapshot_sha256": digest,
        "changed": changed,
    }
    return base, snapshot, changed, intent


def _published_candidate(profile: MacProfile, state: State) -> PublishedCandidate | None:
    """Continue from the latest accepted publication in this physical copy."""
    from factory.runtime.transport.evidence import prompt_request

    nodes = {node["id"]: node for node in state["graph"]["nodes"]}
    for event in reversed(state["events"]):
        node_id, dispatch_id = event.get("node"), event.get("dispatch_id")
        if (
            event["event"] != "finished"
            or event.get("outcome") != "PASS"
            or not node_id
            or not dispatch_id
        ):
            continue
        invocation = _invocation_path(profile.control, dispatch_id)
        applied = _read_json(invocation / "applied.json")
        writer = nodes.get(node_id)
        if applied is None and (writer is None or not writer.get("owns")):
            continue
        request = prompt_request(state, dispatch_id)
        address = applied.get("address") if isinstance(applied, dict) else None
        if (
            not isinstance(address, dict)
            or request is None
            or writer is None
            or not writer.get("owns")
            or request.get("node") != node_id
            or not isinstance(address.get("handle"), str)
            or address["handle"] != request.get("session")
            or not isinstance(address.get("operation_key"), str)
            or address["operation_key"] != request.get("operation_key")
            or type(address.get("generation")) is not int
        ):
            raise SnapshotRejected("Previous macOS writer publication is incomplete")
        original = replace(
            profile,
            invocation=invocation,
            snapshot=invocation / "snapshot",
            node_id=node_id,
            dispatch_id=dispatch_id,
            handle=address["handle"],
            generation=address["generation"],
            operation_key=address["operation_key"],
            owns=tuple(writer["owns"]),
        )
        result = _verify_result(original)
        if result is None or result.get("status") != "completed":
            raise SnapshotRejected("Previous macOS writer result is missing")
        base, snapshot, changed, intent = _publication_data(original, result)
        recorded, _, _ = _publication_paths(original)
        if _read_json(recorded) != intent or applied != intent:
            raise SnapshotRejected("Previous macOS writer publication changed")
        _validate_apply_target(original, base, snapshot, changed, resumed=True)
        _verify_target_entries(original.target, base, snapshot)
        return PublishedCandidate(
            original.snapshot, snapshot, sorted(_previous_paths(original) | set(changed))
        )
    return None


def _publish_files(profile: MacProfile, result: dict[str, object]) -> None:
    intent_path, backup, applied_path = _publication_paths(profile)
    base, snapshot, changed, intent = _publication_data(profile, result)
    resumed = intent_path.exists() or intent_path.is_symlink()
    if resumed and _read_json(intent_path) != intent:
        raise SnapshotRejected("Interrupted publication belongs to another snapshot")
    _validate_apply_target(profile, base, snapshot, changed, resumed=resumed)
    _validate_publication_staging(profile, changed, resumed=resumed)
    if not resumed:
        if applied_path.exists() or applied_path.is_symlink():
            raise SnapshotRejected("Applied receipt lacks a publication intent")
        for path in changed:
            if path in base:
                data = (profile.target / path).read_bytes()
                if _digest(data) != base[path]["sha256"]:
                    raise SnapshotRejected(f"Target bytes changed before publication: {path}")
                _atomic_write(backup / path, data, create_only=True)
        _atomic_json(intent_path, intent, create_only=True)
    _apply_changes(profile, snapshot, base, changed)
    (profile.invocation / _PUBLICATION_STAGE).unlink(missing_ok=True)
    _atomic_json(applied_path, intent, create_only=True)


def _rollback_publication(profile: MacProfile, result: dict[str, object]) -> None:
    intent_path, backup, applied_path = _publication_paths(profile)
    if not intent_path.exists() and not intent_path.is_symlink():
        return
    base, snapshot, changed, intent = _publication_data(profile, result)
    if _read_json(intent_path) != intent:
        raise SnapshotRejected("Interrupted publication belongs to another snapshot")
    _validate_apply_target(profile, base, snapshot, changed, resumed=True)
    _validate_publication_staging(profile, changed, resumed=True)
    for path in reversed(changed):
        current = _target_entry(profile.target, path)
        if current != base.get(path):
            if current != snapshot.get(path):
                raise SnapshotRejected(
                    f"Target edits conflict with interrupted publication: {path}"
                )
            _apply_path(profile, path, base.get(path), source=backup)
    _verify_target_entries(profile.target, base, base)
    (profile.invocation / _PUBLICATION_STAGE).unlink(missing_ok=True)
    applied_path.unlink(missing_ok=True)
    intent_path.unlink()


def apply_attempt(
    profile: MacProfile,
    *,
    ledger: Ledger,
    binding: Binding,
    pending: dict[str, object],
) -> None:
    """Publish the inspected files and their report in one receiver mutation."""
    from factory.isolated_runs.binding import read_binding, require_copy_grant
    from factory.runtime.workflow_config import check_config
    from factory.runtime.workflow_core import Invalid

    with _journal_lock(profile):
        if read_binding(profile.control) != binding:
            raise PublicationRevoked("macOS attempt binding changed")
        require_copy_grant(ledger.root, binding)
        state = ledger.read()
        attempt = state["nodes"].get(profile.node_id)
        if (
            attempt is None
            or attempt.get("dispatch_id") != profile.dispatch_id
            or attempt["status"] not in {"running", "unknown"}
        ):
            raise PublicationRevoked("macOS generation is no longer allowed to publish")
        result = _verify_result(profile)
        if result is None or result.get("status") != "completed":
            raise PublicationRevoked("macOS worker invocation did not complete successfully")
        draft = cast(dict[str, object], pending["draft"])
        try:
            check_config(state)
            _check_publication(ledger, profile, binding)
            proof_id = str(result["proof_id"])
            _resume_unknown(ledger, profile.node_id, profile.dispatch_id, proof_id)
            if profile.owns and draft.get("outcome") == "PASS":
                _publish_files(profile, result)
                if profile.task_copy is not None:
                    _record_success_cessation(ledger, profile, proof_id)
                    _integrate_task(ledger, profile, proof_id)
                    try:
                        _finish_attempt_report(ledger, profile, draft, pending, proof_id)
                    except Invalid as exc:
                        _reject_task_report(ledger, profile.control, profile.dispatch_id, str(exc))
                    else:
                        _commit_task_report(ledger, profile.control, profile.dispatch_id)
                    return
            else:
                _verify_snapshot(profile, result)
                base = _base_entries(profile)
                _validate_apply_target(profile, base, base, [], resumed=False)
            _finish_attempt_report(ledger, profile, draft, pending, proof_id)
        except PublicationInterrupted:
            raise
        except (ValueError, KeyError) as exc:
            if profile.task_copy is not None and profile.owns and draft.get("outcome") == "PASS":
                raise PublicationInterrupted(
                    f"Task handoff requires reconciliation: {exc}"
                ) from exc
            try:
                if profile.owns:
                    _rollback_publication(profile, result)
            except (OSError, ValueError) as rollback_error:
                raise PublicationInterrupted(
                    f"Cannot roll back publication: {rollback_error}"
                ) from exc
            if isinstance(exc, PublicationRevoked):
                raise
            raise SnapshotRejected(str(exc)) from exc
        except OSError as exc:
            raise PublicationInterrupted(f"Publication interrupted: {exc}") from exc


def _finish_attempt_report(
    ledger: Ledger,
    profile: MacProfile,
    draft: dict[str, object],
    pending: dict[str, object],
    proof_id: str,
) -> None:
    from factory.runtime.implement_runtime import finish_report_under_mutation

    ledger.prepare_report(
        profile.node_id,
        draft,
        cast(list[str], pending["receipt_ids"]),
        submit=True,
        expected_generation=profile.generation,
        expected_handle=profile.handle,
        expected_operation_key=profile.operation_key,
    )
    _record_success_cessation(ledger, profile, proof_id)
    if not finish_report_under_mutation(ledger, profile.node_id, profile.dispatch_id):
        raise SnapshotRejected("macOS report was not eligible to finish")


def _integrate_task(ledger: Ledger, profile: MacProfile, proof_id: str) -> None:
    from factory.contracts.admission import WorkerBinding, WorkerEvidence
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.task_result import publish_writer

    assert profile.task_copy is not None
    instruction, ticket = profile.task_copy
    registry = Registry(ledger.root)
    evidence = WorkerEvidence(
        ticket=ticket,
        binding=WorkerBinding(
            node_id=profile.node_id, handle=profile.handle, generation=profile.generation
        ),
        status="effects_stopped",
        operation_key=profile.operation_key,
        proof_id=proof_id,
    )
    registry.reconcile_worker(evidence)
    run = registry.get(profile.run_id)
    state = ledger.read()
    node = next(node for node in state["graph"]["nodes"] if node["id"] == instruction.node)
    try:
        publish_writer(profile.control, run, state, node, run.worker_admissions[ticket.dispatch_id])
    except (OSError, ValueError) as exc:
        raise PublicationInterrupted(
            f"Task integration held for {instruction.task}: {exc}"
        ) from exc


def _commit_task_report(ledger: Ledger, directory: Path, dispatch: str) -> None:
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.task_result import commit_writer
    from factory.runtime.workflow_core import graph_identity

    def record(intent: IntegrationIntent) -> None:
        stopped = intent.result.stopped
        assert stopped.binding is not None
        with ledger.locked(wait=True):
            state = ledger.read()
            if not any(
                event["event"] == "task_integrated" and event.get("dispatch_id") == dispatch
                for event in state["events"]
            ):
                ledger.save(
                    state,
                    "task_integrated",
                    task=intent.result.task,
                    node=stopped.binding.node_id,
                    dispatch_id=dispatch,
                    result=intent.after,
                    evidence=graph_identity(intent.model_dump(mode="json")),
                )

    state = ledger.read()
    commit_writer(directory, Registry(ledger.root).get(state["run_id"]), state, dispatch, record)


def _reject_task_report(ledger: Ledger, directory: Path, dispatch: str, reason: str) -> None:
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.task_result import reject_writer

    def record(intent: IntegrationIntent, rejection: str) -> None:
        binding = intent.result.stopped.binding
        proof = intent.result.stopped.proof_id
        assert binding is not None and proof is not None
        node_id = binding.node_id
        status = ledger.read()["nodes"][node_id]["status"]
        if status == "running":
            ledger.unknown(node_id, rejection, expected_dispatch=dispatch)
        if status != "blocked":
            ledger.resolve(node_id, "blocked", proof, expected_dispatch=dispatch)

    state = ledger.read()
    reject_writer(
        directory, Registry(ledger.root).get(state["run_id"]), state, dispatch, reason, record
    )


def release_attempt(profile: MacProfile, proof_id: str) -> bool:
    """Record a worker release and report whether the receipt was new."""
    return _persist_release(profile.invocation, profile.address, proof_id)


def _persist_release(invocation: Path, address: dict[str, object], proof_id: str) -> bool:
    path = invocation / "released.json"
    record = {"address": address, "proof_id": proof_id, "status": "released"}
    if not path.exists() and not path.is_symlink():
        _atomic_json(path, record, create_only=True)
        return True
    existing = _read_json(path)
    if existing != record:
        raise ValueError("macOS worker release conflicts with its proof")
    return False


def _result_for_address(control: Path, address: dict[str, object]) -> dict[str, object] | None:
    dispatch = address.get("dispatch_id")
    if not isinstance(dispatch, str) or not re.fullmatch(r"[0-9a-f]{32}", dispatch):
        return None
    invocation = _invocation_path(control, dispatch)
    intent = invocation / "publication.json"
    if intent.exists() or intent.is_symlink():
        return None
    return read_result(invocation, address)


class MacosCessationObserver:
    """Observe durable cessation receipts for a native Local attempt."""

    def __init__(self, *, stop: bool = False) -> None:
        self.stop = stop

    def observe(self, address: object) -> CessationObservation | None:
        from factory.isolated_runs.binding import control_directory
        from factory.runtime.implement_runtime import CessationObservation

        control = control_directory()
        handle = getattr(address, "handle", None)
        if control is None or handle is None:
            return None
        request = cast(dict[str, object], asdict(cast(Any, address)))
        result = _result_for_address(control, request)
        if result is None:
            return None
        return CessationObservation(
            cast(Any, address),
            "effects_stopped",
            str(result["proof_id"]),
            direct_requests=cast(list[dict[str, object]] | None, result.get("pydantic_requests")),
        )

    def release(self, address: object) -> bool:
        """Confirm that the verified release receipt exists."""
        from factory.isolated_runs.binding import control_directory

        control = control_directory()
        if control is None:
            return False
        request = cast(dict[str, object], asdict(cast(Any, address)))
        result = _result_for_address(control, request)
        if result is None:
            return False
        invocation = _invocation_path(control, str(request["dispatch_id"]))
        _persist_release(invocation, request, cast(str, result["proof_id"]))
        return True


def _pending_report(profile: MacProfile) -> dict[str, object] | None:
    value = _read_json(profile.invocation / "pending-report.json")
    if not isinstance(value, dict):
        return None
    if (
        value.get("address") != profile.address
        or not isinstance(value.get("draft"), dict)
        or not isinstance(value.get("receipt_ids"), list)
    ):
        return None
    return value


def _prepare_packet(ledger: Ledger, node_id: str, *, direct: bool = False) -> bytes:
    from factory.runtime.transitions.packets import prepare_packet, protected_packet_prompt

    if direct:
        prepare_packet(ledger, node_id, runner="pydantic")
        return ledger.read()["nodes"][node_id]["packet_file"]["sha256"].encode("ascii")
    prepare_packet(ledger, node_id, pilot_tool=True)
    return protected_packet_prompt(ledger.read()["nodes"][node_id]).encode("utf-8")


@contextmanager
def _journal_lock(profile: MacProfile) -> Iterator[None]:
    from factory.runtime.workflow_core import lock

    with lock(profile.control / "receiver.lock", wait=True):
        yield


def _hold_unknown(
    ledger: Ledger, profile: MacProfile, node_id: str, dispatch_id: str, reason: str
) -> None:
    from factory.runtime.scheduling.dispatch import mark_unknown
    from factory.runtime.workflow_core import require

    with _journal_lock(profile):
        if profile.direct:
            from factory.isolated_runs.pydantic_worker.evidence import hold_interrupted

            hold_interrupted(ledger, profile.control, node_id, dispatch_id, reason)
            return
        with ledger.locked():
            current = ledger.read()
            require(
                current["workspace"] == str(profile.journal_root or profile.target),
                "macOS workspace changed",
            )
            attempt = current["nodes"].get(node_id)
            if attempt is None or attempt.get("dispatch_id") != dispatch_id:
                return
            if attempt["status"] in {"reserved", "running"}:
                mark_unknown(attempt, reason)
                ledger.save(current, "unknown", node=node_id, reason=reason)


def _resume_unknown(ledger: Ledger, node_id: str, dispatch_id: str, proof_id: str) -> None:
    from factory.runtime.workflow_core import require

    current = ledger.read()
    attempt = current["nodes"].get(node_id)
    require(
        attempt is not None and attempt.get("dispatch_id") == dispatch_id,
        "macOS attempt changed before publication",
    )
    assert attempt is not None
    if attempt["status"] == "unknown":
        ledger.resolve(node_id, "running", proof_id, expected_dispatch=dispatch_id)


def _record_transport_return(
    ledger: Ledger, profile: MacProfile, result: dict[str, object]
) -> None:
    from factory.runtime.workflow_core import require

    exit_code = result.get("exit_code")
    with _journal_lock(profile):
        with ledger.locked():
            state = ledger.read()
            attempt = state["nodes"].get(profile.node_id)
            if attempt is None or attempt.get("dispatch_id") != profile.dispatch_id:
                return
            if any(
                event.get("event") == "transport_returned"
                and event.get("node") == profile.node_id
                and event.get("dispatch_id") == profile.dispatch_id
                and event.get("operation") == "prompt"
                for event in state["events"]
            ):
                return
            details: dict[str, object] = {
                "node": profile.node_id,
                "dispatch_id": profile.dispatch_id,
                "operation": "prompt",
                "session": profile.handle,
                "status": str(result.get("status")),
            }
            if profile.direct:
                details["harness"] = profile.direct.harness
                details["pydantic_requests"] = result["pydantic_requests"]
            if isinstance(exit_code, int):
                details["exit_code"] = exit_code
            require(attempt.get("handle") == profile.handle, "macOS attempt changed")
            require(
                state["workspace"] == str(profile.journal_root or profile.target),
                "macOS workspace changed",
            )
            ledger.save(state, "transport_returned", **details)


def _mark_blocked(
    ledger: Ledger,
    profile: MacProfile,
    proof_id: str,
    reason: str,
    *,
    stopped: bool,
) -> None:
    from factory.runtime.implement_runtime import (
        CessationObservation,
        record_pilot_cessation,
    )
    from factory.runtime.scheduling.dispatch import mark_unknown
    from factory.runtime.workflow_core import require

    address = _attempt_address_for(profile)
    with _journal_lock(profile):
        with ledger.locked():
            state = ledger.read()
            require(
                state["workspace"] == str(profile.journal_root or profile.target),
                "macOS workspace changed",
            )
            attempt = state["nodes"].get(profile.node_id)
            require(attempt is not None, "macOS attempt disappeared")
            assert attempt is not None
            if attempt.get("dispatch_id") != profile.dispatch_id:
                return
            if attempt["status"] in {"reserved", "running"}:
                mark_unknown(attempt, reason)
                ledger.save(state, "unknown", node=profile.node_id, reason=reason)
                state = ledger.read()
                attempt = state["nodes"][profile.node_id]
            if attempt["status"] != "unknown":
                return
            release_attempt(profile, proof_id)
            observation = CessationObservation(address, "effects_stopped", proof_id, None)
            record_pilot_cessation(
                ledger, state, observation, stopped=stopped or attempt.get("submission") is not None
            )


def _record_success_cessation(ledger: Ledger, profile: MacProfile, proof_id: str) -> None:
    from factory.runtime.implement_runtime import (
        CessationObservation,
        record_pilot_cessation,
    )
    from factory.runtime.workflow_core import require

    address = _attempt_address_for(profile)
    with ledger.locked():
        state = ledger.read()
        require(
            state["workspace"] == str(profile.journal_root or profile.target),
            "macOS workspace changed",
        )
        attempt = state["nodes"].get(profile.node_id)
        require(
            attempt is not None
            and attempt.get("dispatch_id") == profile.dispatch_id
            and attempt.get("handle") == profile.handle
            and attempt.get("status") == "running",
            "macOS attempt changed before cessation",
        )
        if any(
            event.get("event") == "pilot_worker_stopped"
            and event.get("dispatch_id") == profile.dispatch_id
            and event.get("node") == profile.node_id
            and event.get("status") == "effects_stopped"
            for event in state["events"]
        ):
            return
        release_attempt(profile, proof_id)
        observation = CessationObservation(address, "effects_stopped", proof_id, None)
        record_pilot_cessation(ledger, state, observation, stopped=False)


def _launch_attempt(
    ledger: Ledger,
    state: State,
    profile: MacProfile,
    agent_id: str,
) -> tuple[subprocess.Popen[bytes] | None, str | None]:
    from factory.isolated_runs.binding import mutation, read_binding
    from factory.runtime.run_journal import LEDGER_EVENT
    from factory.runtime.scheduling.run_sessions import RunSessions
    from factory.runtime.workflow_config import check_config
    from factory.runtime.workflow_core import graph_identity, require

    node_id, dispatch_id = profile.node_id, profile.dispatch_id
    with mutation(ledger.root, config=str(state["config"]["_path"])) as run_id:
        with ledger.locked():
            current = ledger.read()
            attempt = current["nodes"][node_id]
            require(
                run_id == profile.run_id == current["run_id"]
                and current["workspace"] == str(profile.journal_root or profile.target)
                and current.get("epochs", {}).get(agent_id, 0) == profile.generation
                and attempt["status"] == "reserved"
                and attempt.get("dispatch_id") == dispatch_id
                and not attempt.get("prompt_submitted"),
                "macOS attempt changed before launch",
            )
            check_config(current)
            operation_key = graph_identity([current["run_id"], dispatch_id, "prompt"])
            intent = _read_json(profile.invocation / "intent.json")
            request = _read_json(profile.invocation / "request.json")
            require(
                operation_key == profile.operation_key
                and isinstance(intent, dict)
                and intent.get("address") == profile.address
                and intent.get("target") == str(profile.target)
                and intent.get("draft") == str(profile.draft)
                and isinstance(request, dict)
                and intent.get("request_sha256") == _digest_json(request)
                and request.get("address") == profile.address,
                "macOS launch intent changed",
            )
            assert isinstance(request, dict)
            if profile.task_copy is not None:
                from factory.database.sqlite.isolated_run_registry import Registry
                from factory.isolated_runs.task_result import verify_dispatch

                instruction, ticket = profile.task_copy
                registry = Registry(ledger.root)
                validate_binding_checkout(
                    profile.target, read_binding(profile.control), task=instruction
                )
                verify_dispatch(
                    profile.control, registry.get(profile.run_id), current, instruction, dispatch_id
                )
                registry.check_worker_grant(ticket)
            RunSessions(current).bind(
                agent_id, profile.handle, profile.model, expected_model=profile.model
            )
            attempt["status"] = "running"
            attempt["handle"] = profile.handle
            attempt["prompt_submitted"] = True
            current["events"].append(
                LEDGER_EVENT.validate_python(
                    {
                        "at": time.time(),
                        "event": "bound",
                        "node": node_id,
                        "dispatch_id": dispatch_id,
                        "handle": profile.handle,
                        "model": profile.model,
                    }
                )
            )
            ledger.save(
                current,
                "transport_requested",
                node=node_id,
                dispatch_id=dispatch_id,
                operation="prompt",
                session=profile.handle,
                operation_key=operation_key,
                model=profile.model,
                effort=profile.effort,
                argv=request["argv"],
            )
        # Stop uses the same host lock. The durable ledger transaction has ended.
        if profile.task_copy is not None:
            from factory.contracts.admission import WorkerBinding
            from factory.database.sqlite.isolated_run_registry import Registry

            Registry(ledger.root).confirm_worker_binding(
                profile.task_copy[1],
                WorkerBinding(
                    node_id=node_id, handle=profile.handle, generation=profile.generation
                ),
            )
        try:
            return spawn_helper(profile), None
        except OSError as exc:
            return None, str(exc)


class _TurnFailed(Exception):
    """The original model turn failed while its process may still have effects."""


def _observe_result(invocation: Path, address: dict[str, object]) -> dict[str, object] | None:
    result = read_result(invocation, address)
    if result is None and _turn_failed(invocation, address):
        raise _TurnFailed
    return result


def _wait_for_result(
    profile: MacProfile, helper: subprocess.Popen[bytes] | None
) -> dict[str, object] | None:
    from factory.isolated_runs.local_attempt import await_attempt

    return await_attempt(
        _attempt_address_for(profile),
        observe=lambda address, _: _observe_result(profile.invocation, asdict(address)),
        stopped=lambda: _has_revocation(profile),
        request_stop=lambda _: revoke_attempt(profile, "stop or generation revoked"),
        interval=0.1,
        exited=(lambda: helper.poll() is not None) if helper is not None else None,
    )


def _record_snapshot_rejection(
    ledger: Ledger, profile: MacProfile, node_id: str, dispatch_id: str, reason: str
) -> None:
    from factory.runtime.workflow_core import require

    with _journal_lock(profile):
        with ledger.locked():
            current = ledger.read()
            require(current["workspace"] == str(profile.target), "macOS workspace changed")
            if current["nodes"][node_id].get("dispatch_id") == dispatch_id:
                ledger.save(
                    current,
                    "macos_snapshot_rejected",
                    node=node_id,
                    dispatch_id=dispatch_id,
                    reason=reason,
                    evidence=_digest_json({"violations": reason}),
                )


def _finalize_attempt(
    ledger: Ledger,
    binding: Binding,
    profile: MacProfile,
    result: dict[str, object],
    node_id: str,
    dispatch_id: str,
) -> None:
    from factory.runtime.packets.content import packet_confirmed
    from factory.runtime.state_io import parse_report_draft
    from factory.runtime.workflow_core import require

    _record_transport_return(ledger, profile, result)
    stopped = (profile.control / "stop.json").exists()
    if _has_revocation(profile):
        with suppress(ValueError):
            revoke_attempt(profile, "stop or generation revoked")
    proof_id = str(result["proof_id"])
    if result["status"] != "completed":
        outcome = (
            "macOS executor could not start"
            if result["status"] == "not_started"
            else f"macOS worker invocation failed with exit code {result.get('exit_code')}"
        )
        if profile.direct:
            outcome = f"Pydantic worker stopped ({result.get('protocol_error')})"
        elif result.get("protocol_error") in {"codex_error", "turn_failed"}:
            outcome = f"{outcome}; transport reported {result['protocol_error']}"
        _mark_blocked(
            ledger,
            profile,
            proof_id,
            outcome,
            stopped=stopped,
        )
        return
    attempt = ledger.read()["nodes"][node_id]
    if "packet_receipt" in attempt and not packet_confirmed(attempt):
        _mark_blocked(
            ledger,
            profile,
            proof_id,
            "Local worker finished without acknowledging its assignment packet",
            stopped=stopped,
        )
        return
    pending = _pending_report(profile)
    if pending is None:
        if (profile.invocation / "publication.json").exists():
            _hold_unknown(
                ledger, profile, node_id, dispatch_id, "Publication report is unavailable"
            )
            return
        _mark_blocked(
            ledger,
            profile,
            proof_id,
            "macOS worker did not submit a report draft",
            stopped=stopped,
        )
        return
    try:
        draft = parse_report_draft(pending["draft"])
        require(
            draft.get("run_id") == profile.run_id
            and draft.get("node_id") == profile.node_id
            and draft.get("dispatch_id") == profile.dispatch_id,
            "macOS report belongs to another attempt",
        )
    except (ValueError, KeyError) as exc:
        if (profile.invocation / "publication.json").exists():
            _hold_unknown(ledger, profile, node_id, dispatch_id, str(exc))
            return
        _mark_blocked(
            ledger,
            profile,
            proof_id,
            f"macOS worker report draft is invalid: {exc}",
            stopped=stopped,
        )
        return
    try:
        apply_attempt(profile, ledger=ledger, binding=binding, pending=pending)
    except PublicationInterrupted as exc:
        if profile.task_copy is not None and ledger.read()["nodes"][node_id]["status"] == "done":
            # The journal finished, but the combined checkout still needs promotion.
            # Recover that checkpoint before dispatching or verifying further work.
            raise
        _hold_unknown(ledger, profile, node_id, dispatch_id, str(exc))
        return
    except PublicationRevoked as exc:
        outcome = f"invocation ended with exit code {result.get('exit_code')}"
        if not profile.direct:
            outcome += " and turn.completed"
        _mark_blocked(ledger, profile, proof_id, f"{exc}; {outcome}", stopped=stopped)
        return
    except SnapshotRejected as exc:
        _record_snapshot_rejection(ledger, profile, node_id, dispatch_id, str(exc))
        _mark_blocked(ledger, profile, proof_id, str(exc), stopped=stopped)
        return


def claim_attempt(ledger: Ledger, directory: Path, node_id: str) -> None:
    from factory.isolated_runs.binding import mutation
    from factory.runtime.implement_runtime import prepare_managed_pilot_session
    from factory.runtime.workflow_core import require

    prepare_managed_pilot_session(ledger, node_id)
    ticket = ledger.next_actions()["assignment_tickets"].get(node_id)
    require(ticket is not None, "QUEUED_ASSIGNMENT: task is no longer eligible")
    state = ledger.read()
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    instruction = None
    if state.get("parallel_worktree") and node.get("owns"):
        from factory.database.sqlite.isolated_run_registry import Registry
        from factory.isolated_runs.task_result import prepare_writer

        with mutation(ledger.root):
            run = Registry(ledger.root).get(state["run_id"])
            instruction = prepare_writer(directory, ledger.root, run, state, node, ticket)
    ledger.claim(node_id, ticket=ticket, task_copy=instruction)


def drive_attempt(ledger: Ledger, directory: Path, binding: Binding, node_id: str) -> None:
    """Run one Local attempt on a private draft and verify its snapshot."""
    from factory.environment import settings, use_environment
    from factory.isolated_runs.binding import CONTROL
    from factory.isolated_runs.local_attempt import run_attempt
    from factory.runtime.contracts import agent_key
    from factory.runtime.implement_runtime import worker_report_ingress
    from factory.runtime.scheduling.run_sessions import RunSessions
    from factory.runtime.workflow_core import graph_identity, require
    from factory.runtime.workflow_graph import validate_graph

    state = ledger.read()
    attempt = state["nodes"][node_id]
    environment = {
        **settings(),
        CONTROL: str(directory),
        "FACTORY_PILOT_NODE": node_id,
        "FACTORY_PILOT_DISPATCH": str(attempt.get("dispatch_id", "")),
    }
    with use_environment(environment):
        if attempt["status"] in {"unknown", "blocked", "done"}:
            return
        if attempt["status"] == "pending":
            claim_attempt(ledger, directory, node_id)
            state = ledger.read()
            attempt = state["nodes"][node_id]
        require(attempt["status"] == "reserved", "macOS attempt is not reserved")
        validate_graph(state["graph"], state["config"], ledger.root)
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        agent_id = agent_key(node)
        selected = state["config"]["profiles"][state["graph"]["agents"][agent_id]["profile"]]
        executable = "" if selected["runner"] == "pydantic" else codex_executable()
        dispatch_id = attempt["dispatch_id"]
        generation = state.get("epochs", {}).get(agent_id, 0)
        session = RunSessions(state).acp_name(agent_id)
        operation_key = graph_identity([state["run_id"], dispatch_id, "prompt"])
        profile = profile_for(
            control=directory,
            state=state,
            binding=binding,
            node_id=node_id,
            dispatch_id=dispatch_id,
            handle=session,
            generation=generation,
            operation_key=operation_key,
            codex=executable,
        )
        packet = _prepare_packet(ledger, node_id, direct=profile.direct is not None)
        candidate = _published_candidate(profile, state) if profile.start_tree is None else None
        prepare_invocation(profile, packet, candidate=candidate)

        def observe_launch(
            launch: tuple[subprocess.Popen[bytes] | None, str | None],
        ) -> tuple[dict[str, object] | None, str | None]:
            helper, failure = launch
            return (_wait_for_result(profile, helper) if failure is None else None, failure)

        try:
            result, spawn_failure = run_attempt(
                ingress=worker_report_ingress(
                    ledger,
                    _attempt_address_for(profile),
                    profile.socket,
                    worker_uid=os.geteuid(),
                    worker_gid=os.getegid(),
                    macos_pending_path=profile.invocation / "pending-report.json",
                    macos_draft_root=profile.draft,
                    local=True,
                ),
                start=lambda: _launch_attempt(ledger, state, profile, agent_id),
                observe=observe_launch,
            )
        except _TurnFailed:
            _hold_failed_turn(ledger, profile)
            return
        if spawn_failure is not None:
            _mark_blocked(
                ledger,
                profile,
                _digest_json({"address": profile.address, "not_started": spawn_failure}),
                f"macOS helper launch failed: {spawn_failure}",
                stopped=False,
            )
            return
        _handle_observed_result(ledger, binding, profile, result)


def _review_profile(
    state: State, directory: Path, binding: Binding, job: ManagedReviewJob, submission: str
) -> MacProfile:
    return profile_for(
        control=directory,
        state=state,
        binding=binding,
        node_id=job.transport_node,
        dispatch_id=job.dispatch,
        handle=job.handle,
        generation=job.generation,
        operation_key=job.operation("prompt"),
        review=job,
        review_submission=submission,
    )


def _seal_review(
    profile: MacProfile, job: ManagedReviewJob, result: dict[str, object], *, stopped: bool
) -> None:
    from factory.review.review_run import managed_review_checkpoint

    thread = result.get("thread_id")
    failed = stopped or _has_revocation(profile) or result["status"] != "completed"
    if not failed:
        try:
            _verify_snapshot(profile, result)
        except SnapshotRejected:
            failed = True
    proof_id = str(result["proof_id"])
    release_attempt(profile, proof_id)
    value = {
        "proof_id": proof_id,
        "operation_key": profile.operation_key,
        "stop": failed,
        "thread_id": thread,
    }
    with chdir(profile.target):
        managed_review_checkpoint(profile.target, job, "sealed", value)


def recover_review(
    ledger: Ledger, directory: Path, binding: Binding, job: ManagedReviewJob
) -> None:
    """Import only the original linked Review receipt, without starting an attempt."""
    from factory.isolated_runs.binding import mutation, read_binding
    from factory.review import review_run
    from factory.runtime.final_review import owned_reviews
    from factory.runtime.workflow_core import require

    root = ledger.root
    state = ledger.read()
    profile = _review_profile(
        state, directory, binding, job, review_run.managed_review_submission(job)
    )
    worker = review_run.managed_review_state(root, job)
    if not any("managed_prompt" in fact for fact in worker.evidence):
        return
    result = _verify_result(profile)
    if result is None:
        return
    with mutation(root):
        owner = owned_reviews(ledger.read()).get(job.review_id)
        require(
            read_binding(directory) == binding
            and owner is not None
            and owner.run_id == job.parent == binding.run_id
            and owner.snapshot_id == job.snapshot_id
            and review_run.managed_review_state(root, job) == worker,
            "Review recovery differs from the original Runtime, candidate or attempt",
        )
        _seal_review(profile, job, result, stopped=False)


def drive_review(
    ledger: Ledger, directory: Path, binding: Binding, job: ManagedReviewJob, submission: str
) -> Literal["progress", "waiting", "held"]:
    from factory.database.provider import current_database
    from factory.isolated_runs.binding import mutation, require_worker_confirmation
    from factory.isolated_runs.local_attempt import run_attempt
    from factory.review import review_run
    from factory.runtime.implement_runtime import worker_report_ingress
    from factory.runtime.workflow_core import require

    root = ledger.root
    state = ledger.read()
    profile = _review_profile(state, directory, binding, job, submission)
    worker = review_run.managed_review_state(root, job)
    try:
        with mutation(root):
            run = current_database().processes.get(root, job.review_id)
            review_run.review_worker_slot(run, job.node, job.parent, job.dispatch)
            if worker.handle is None:
                review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
        require_worker_confirmation(job.parent, job.dispatch, job.node, job.handle, job.generation)
    except ValueError as exc:
        if "QUEUED_CAPACITY" not in str(exc):
            raise
        return "waiting"
    worker = review_run.managed_review_state(root, job)
    if any("managed_prompt" in fact for fact in worker.evidence):
        result = _verify_result(profile)
        if result is None:
            return "held"
        with mutation(root):
            _seal_review(profile, job, result, stopped=False)
        return "progress"

    packet = review_run.managed_review_packet(root, job)
    profile = replace(profile, codex=codex_executable())
    candidate = _published_candidate(profile, state) if profile.start_tree is None else None
    prepare_invocation(profile, (_canonical(packet) + "\n").encode(), candidate=candidate)

    def launch() -> subprocess.Popen[bytes] | None:
        with mutation(root) as parent:
            current = review_run.managed_review_state(root, job)
            require(
                parent == job.parent
                and not any("managed_prompt" in fact for fact in current.evidence),
                "Review launch was already requested",
            )
            review_run.managed_review_checkpoint(
                root, job, "prompt", {"operation_key": profile.operation_key}
            )
            try:
                return spawn_helper(profile)
            except OSError:
                proof_id = _digest_json([profile.address, "helper-not-started"])
                with chdir(root):
                    review_run.managed_review_checkpoint(
                        root,
                        job,
                        "sealed",
                        {
                            "operation_key": profile.operation_key,
                            "proof_id": proof_id,
                            "stop": True,
                        },
                    )
                return None

    def reply(request: dict[str, Any]) -> object:
        require(not _has_revocation(profile), "Review route changed")
        return review_run.managed_review_reply(root, job, request)

    def observe(helper: subprocess.Popen[bytes] | None) -> dict[str, object] | None:
        return _wait_for_result(profile, helper) if helper is not None else None

    try:
        result = run_attempt(
            ingress=worker_report_ingress(
                ledger,
                _attempt_address_for(profile),
                profile.socket,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                review_delivery=reply,
                local=True,
            ),
            start=launch,
            observe=observe,
        )
    except _TurnFailed:
        return "held"
    if result is None:
        return "held"
    if not _has_revocation(profile):
        with mutation(root):
            _seal_review(profile, job, result, stopped=False)
    return "progress"


def stop_review(
    root: Path,
    state: State,
    directory: Path,
    binding: Binding,
    job: ManagedReviewJob,
    submission: str,
) -> None:
    from factory.review import review_run

    profile = _review_profile(state, directory, binding, job, submission)
    worker = review_run.managed_review_state(root, job)
    if not any("managed_prompt" in fact for fact in worker.evidence):
        # Bound only names a reserved native invocation. No launch happens before prompt intent.
        with chdir(root):
            review_run.managed_review_checkpoint(
                root,
                job,
                "sealed",
                {
                    "operation_key": profile.operation_key,
                    "proof_id": _digest_json([profile.address, "stopped-before-launch"]),
                    "stop": True,
                },
            )
        return
    revoke_attempt(profile, "Run stopped before Review reply qualified")
    if (result := _verify_result(profile)) is not None:
        _seal_review(profile, job, result, stopped=True)


def _attempt_address_for(profile: MacProfile) -> AttemptAddress:
    from factory.runtime.implement_runtime import AttemptAddress

    return AttemptAddress(
        profile.run_id,
        profile.node_id,
        profile.dispatch_id,
        profile.operation_key,
        profile.handle,
        profile.generation,
    )


def _recover_profile(
    state: State, directory: Path, binding: Binding, node_id: str
) -> MacProfile | None:
    from factory.runtime.contracts import agent_key
    from factory.runtime.transport.evidence import prompt_request

    attempt = state["nodes"].get(node_id)
    if attempt is None or attempt.get("status") not in {"running", "unknown"}:
        return None
    dispatch_id = attempt.get("dispatch_id")
    handle = attempt.get("handle")
    if not isinstance(dispatch_id, str) or not isinstance(handle, str):
        return None
    request = prompt_request(state, dispatch_id)
    if request is None or request.get("operation") != "prompt":
        return None
    operation_key = str(request.get("operation_key", ""))
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    generation = state.get("epochs", {}).get(agent_key(node), 0)
    return profile_for(
        control=directory,
        state=state,
        binding=binding,
        node_id=node_id,
        dispatch_id=dispatch_id,
        handle=handle,
        generation=generation,
        operation_key=operation_key,
    )


def recover_attempt(ledger: Ledger, directory: Path, binding: Binding, node_id: str) -> None:
    """Apply a recovered helper receipt once when the original invocation ended."""
    profile = _recover_profile(ledger.read(), directory, binding, node_id)
    if profile is None:
        return
    try:
        result = _observe_result(profile.invocation, profile.address)
        if profile.direct is not None and result is None:
            # The previous packet ingress is gone. A detached helper may still own tools.
            revoke_attempt(profile, "Direct receiver interrupted")
    except _TurnFailed:
        _hold_failed_turn(ledger, profile)
        return
    _handle_observed_result(ledger, binding, profile, result)


def _handle_observed_result(
    ledger: Ledger, binding: Binding, profile: MacProfile, result: dict[str, object] | None
) -> None:
    if result is None:
        _hold_unknown(
            ledger,
            profile,
            profile.node_id,
            profile.dispatch_id,
            "macOS worker outcome is unknown; reservation is held",
        )
        return
    _finalize_attempt(ledger, binding, profile, result, profile.node_id, profile.dispatch_id)


def _hold_failed_turn(ledger: Ledger, profile: MacProfile) -> None:
    _hold_unknown(
        ledger,
        profile,
        profile.node_id,
        profile.dispatch_id,
        "macOS transport reported turn_failed; reservation held pending cessation",
    )


def rollback_stopped_publications(ledger: Ledger, directory: Path, binding: Binding) -> None:
    """Undo unpublished effects while the receiver holds its stop lock."""
    _reconcile_pending_task(ledger, directory, stopping=True)
    state = ledger.read()
    for node_id, attempt in state["nodes"].items():
        dispatch = attempt.get("dispatch_id")
        if not isinstance(dispatch, str):
            continue
        intent = _invocation_path(directory, dispatch) / "publication.json"
        if not intent.exists() and not intent.is_symlink():
            continue
        profile = _recover_profile(state, directory, binding, node_id)
        if profile is None:
            continue
        if profile.task_copy is not None:
            continue
        result = _verify_result(profile)
        if result is None or result.get("status") != "completed":
            raise PublicationInterrupted("Stopped publication lacks its original result")
        _rollback_publication(profile, result)


def _reconcile_pending_task(ledger: Ledger, directory: Path, *, stopping: bool) -> str | None:
    """Honor a durable finished or rejected disposition under the receiver lock."""
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.task_result import read_progress
    from factory.runtime.workflow_core import require

    state = ledger.read()
    if not state.get("parallel_worktree"):
        return None
    progress = read_progress(directory, Registry(ledger.root).get(state["run_id"]))
    intent = progress.pending
    if intent is None:
        return None
    stopped = intent.result.stopped
    assert stopped.binding is not None
    dispatch = stopped.ticket.dispatch_id
    node_id = stopped.binding.node_id
    attempt = state["nodes"][node_id]
    require(
        attempt.get("dispatch_id") == dispatch, "Pending integration belongs to another attempt"
    )
    if attempt["status"] == "done":
        _commit_task_report(ledger, directory, dispatch)
    elif stopping or progress.rejection is not None:
        _reject_task_report(
            ledger, directory, dispatch, progress.rejection or "Run stopped before task handoff"
        )
    else:
        require(
            attempt["status"] in {"running", "unknown"},
            "Pending integration has no resumable report",
        )
        return node_id
    return None


def recover_interrupted_attempts(ledger: Ledger, directory: Path, binding: Binding) -> None:
    from factory.runtime.workflow_core import lock, require

    with lock(directory / "receiver.lock", wait=True):
        pending = _reconcile_pending_task(ledger, directory, stopping=False)
    if pending is not None:
        recover_attempt(ledger, directory, binding, pending)
        with lock(directory / "receiver.lock", wait=True):
            require(
                _reconcile_pending_task(ledger, directory, stopping=False) is None,
                "Pending task integration awaits report reconciliation",
            )
    state = ledger.read()
    for node_id, attempt in state["nodes"].items():
        if attempt.get("status") in {"running", "unknown"} and attempt.get("handle"):
            intent = _invocation_path(directory, str(attempt["dispatch_id"])) / "publication.json"
            if (
                intent.exists()
                or intent.is_symlink()
                or attempt.get("submission") is not None
                or not any(
                    event.get("event") == "pilot_worker_stopped"
                    and event.get("dispatch_id") == attempt.get("dispatch_id")
                    and event.get("node") == node_id
                    for event in state["events"]
                )
            ):
                recover_attempt(ledger, directory, binding, node_id)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--invoke":
        raise SystemExit(_helper_invoke(Path(sys.argv[2])))
    if len(sys.argv) in {5, 6} and sys.argv[1] == "--mcp-stdio":
        review = json.loads(sys.argv[5]) if len(sys.argv) == 6 else None
        raise SystemExit(_mcp_stdio(sys.argv[2], sys.argv[3], sys.argv[4], review))
    raise SystemExit("The macOS worker entry is private")
