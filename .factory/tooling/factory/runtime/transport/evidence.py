"""Stream evidence and recover interrupted transport calls under the checkout lock."""

from hashlib import file_digest
from pathlib import Path

from factory import file_reader
from factory.database.sqlite.adapter import storage_directory, storage_file
from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.transport import streams as transport_streams
from factory.runtime.workflow_core import lock, require


def file_hash(path: Path) -> str:
    with file_reader.open_binary(path) as stream:
        return file_digest(stream, "sha256").hexdigest()


def prompt_request(state: State, dispatch: str) -> LedgerEvent | None:
    return next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "transport_requested"
            and event.get("dispatch_id") == dispatch
            and event.get("operation") == "prompt"
        ),
        None,
    )


def recorded_prompt_return(state: State, request: LedgerEvent) -> LedgerEvent | None:
    return next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "transport_returned"
            and event.get("status") != "stale"
            and all(
                event.get(key) == request.get(key)
                for key in ("node", "dispatch_id", "operation", "session", "stdout", "stderr")
            )
            and event.get("operation_key", request.get("operation_key"))
            == request.get("operation_key")
        ),
        None,
    )


def accepted_prompt(state: State, dispatch: str) -> LedgerEvent | None:
    return next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "transport_returned"
            and event.get("dispatch_id") == dispatch
            and event.get("operation") == "prompt"
            and event.get("exit_code") == 0
            and event.get("status") != "stale"
        ),
        None,
    )


def transport_paths(root: Path, state: State) -> list[Path]:
    directory = storage_directory(root, ".factory/memory/state")
    paths = []
    for name in sorted(set(state.get("transport_artifacts", []))):
        path = storage_file(root, name)
        require(
            path.parent == directory and path.name.startswith(state["run_id"] + "-"),
            "Invalid cleanup ownership",
        )
        require(not path.exists() or path.is_file(), "Unsafe cleanup entry")
        paths.append(path)
    return paths


def pending_transports(
    root: Path, state: State, *, dispatch_id: str | None = None, mutating_only: bool = False
) -> dict[str, tuple[str, str, str]]:
    """Check unfinished ACPX calls while the ledger is locked and identify recoverable streams."""
    pending = {}
    for event in state["events"]:
        if dispatch_id is not None and event.get("dispatch_id") != dispatch_id:
            continue
        stdout = event.get("stdout")
        if not stdout:
            continue
        if event["event"] == "transport_requested":
            pending[stdout] = event
        elif event["event"] in {"transport_interrupted", "transport_returned"}:
            pending.pop(stdout, None)
    streams = {}
    for stdout, event in pending.items():
        if mutating_only and event.get("operation") not in {"create", "prompt", "cancel", "close"}:
            continue
        require(stdout in state.get("transport_artifacts", []), "Unknown transport output")
        lease = storage_file(root, stdout + ".lock")
        if lease.exists():
            with lock(lease):
                pass
            if dispatch_id is None:
                lease.unlink(missing_ok=True)
        for kind, name in (("stdout", stdout), ("stderr", event["stderr"])):
            transport_streams.require_idle(storage_file(root, name))
            streams[name] = (kind, event["node"], event["dispatch_id"])
    return streams
