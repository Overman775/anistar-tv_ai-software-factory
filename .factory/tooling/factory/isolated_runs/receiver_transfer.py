"""Produce a bounded private collect output or scoped Git evidence."""

import json
import os
import tempfile
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from factory.database.provider import current_database
from factory.database.sqlite import artifacts, isolated_run_history, workflow_db
from factory.database.sqlite.adapter import artifact_file, artifact_source_path
from factory.isolated_runs import git_archive, receiver_read
from factory.isolated_runs.binding import Binding, programmatic, read_binding
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_BYTES,
    CLOSED_JOURNAL_DEPTH,
    CLOSED_JOURNAL_MEMBERS,
    COLLECT_HEADER_BYTES,
    COLLECT_OUTPUT,
    ClosedJournal,
    ClosedReadBudget,
    CollectedArtifacts,
    CollectReceipt,
    CollectRequest,
    TerminalObserveRequest,
    owned_outputs,
)
from factory.isolated_runs.receiver_records import Process
from factory.isolated_runs.service import protected_directory
from factory.runtime.contracts import runtime_fingerprint
from factory.runtime.history.artifact_ref import ArtifactDeferred, ArtifactPage
from factory.runtime.workflow_core import lock, require


def _publish_collect(
    directory: Path,
    request: CollectRequest,
    header: bytes,
    bodies: Iterable[bytes],
    limit: int,
    confirm_source: Callable[[], None],
) -> CollectReceipt:
    header_limit = CLOSED_JOURNAL_BYTES if request.purpose == "closure" else COLLECT_HEADER_BYTES
    require(0 < len(header) <= header_limit, "Collect header exceeds its byte limit")
    target = directory / COLLECT_OUTPUT
    require(not target.is_symlink(), "Unsafe collect output path")
    measured = sha256()
    total = 0
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".collect-", delete=False) as file:
        temporary = Path(file.name)
        try:
            for part in (len(header).to_bytes(4), header):
                measured.update(part)
                file.write(part)
                total += len(part)
            body_size = 0
            for chunk in bodies:
                body_size += len(chunk)
                require(body_size <= limit, "Collect body exceeds its byte limit")
                measured.update(chunk)
                file.write(chunk)
            require(body_size == limit, "Incomplete collect body")
            file.flush()
            os.fsync(file.fileno())
            file.close()
            confirm_source()
            require(not target.is_symlink(), "Unsafe collect output path")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return CollectReceipt(
        request=request.identity, sha256=measured.hexdigest(), size=total + body_size
    )


def _artifact_output(
    directory: Path,
    request: CollectRequest,
    page: ArtifactPage | ArtifactDeferred,
    chunks: Iterable[bytes],
    confirm_source: Callable[[], None],
) -> CollectReceipt:
    deferred = isinstance(page, ArtifactDeferred)
    entries = (page.first,) if isinstance(page, ArtifactDeferred) else page.entries
    header = CollectedArtifacts(
        request=request.identity, head=page.head, entries=entries, deferred=deferred
    )
    body_size = 0 if deferred else sum(entry.descriptor.size for entry in entries)
    return _publish_collect(
        directory, request, header.model_dump_json().encode(), chunks, body_size, confirm_source
    )


def encode_closed_journal(journal: ClosedJournal) -> bytes:
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    isolated_run_history.check_closed_documents(journal)
    value = journal.model_dump(mode="json")
    budget = ClosedReadBudget(bytes_left=CLOSED_JOURNAL_BYTES, members_left=CLOSED_JOURNAL_MEMBERS)

    def measure(item: object, depth: int = 0) -> None:
        if isinstance(item, str):
            budget.take(2, 0)
            for offset in range(0, len(item), 4096):
                # Escaping is independent per code point. Count with the same encoder.
                part = encoder.encode(item[offset : offset + 4096]).encode()
                budget.take(len(part) - 2, 0)
        elif isinstance(item, dict):
            depth += 1
            require(depth <= CLOSED_JOURNAL_DEPTH, "Closed journal nesting exceeds its limit")
            punctuation = 2 + len(item) + max(0, len(item) - 1)
            budget.take(punctuation, punctuation)
            for key, child in item.items():
                measure(key, depth)
                measure(child, depth)
        elif isinstance(item, list):
            depth += 1
            require(depth <= CLOSED_JOURNAL_DEPTH, "Closed journal nesting exceeds its limit")
            punctuation = 2 + max(0, len(item) - 1)
            budget.take(punctuation, punctuation)
            for child in item:
                measure(child, depth)
        else:
            budget.take(len(encoder.encode(item).encode()), 0)

    measure(value)
    return encoder.encode(value).encode()


def require_collection_owner(
    directory: Path, request: CollectRequest | TerminalObserveRequest
) -> Binding:
    binding = read_binding(directory)
    receiver_read.validate_fact_source(binding, request.source)
    require(
        (binding.profile_id, binding.collection) == (request.profile_id, request.collection),
        "Collect differs from the original profile or source policy",
    )
    if binding.opensandbox and binding.worker_scope is not None:
        receiver_read.require_sandbox_start(directory, binding, binding.worker_scope)
    return binding


def require_cessation(
    directory: Path,
    binding: Binding,
    request: CollectRequest,
    journal: ClosedJournal,
    process: Process | None,
) -> None:
    view = receiver_read.observation_view(
        directory,
        binding,
        isolated_run_history.closed_state(journal),
        receiver=receiver_read.observation_process(directory, binding),
    )
    require(
        view.run_id == binding.run_id
        and view.result == request.result
        and _closed_process_status(directory, process) == view.process
        and not view.active_commands
        and not view.worker_confirmations_pending
        and not any(row.status in {"active", "unknown"} for row in view.worker_evidence),
        "Collect requires the exact terminal Runtime and verified cessation",
    )


def _closed_process_status(directory: Path, process: Process | None) -> str:
    status = receiver_read.captured_process_status(process)
    require(
        status == "exited"
        or (
            status == "unstarted"
            and not os.path.lexists(directory / "start-receipt.json")
            and not os.path.lexists(directory / "receiver.exited")
        ),
        "Collect requires verified Runtime cessation",
    )
    require(
        receiver_read.read_process(directory, "receiver") == process,
        "Collect original Runtime process identity changed",
    )
    return status


def _check_source(directory: Path, binding: Binding, path: Path, identity: tuple[int, int]) -> None:
    require(
        read_binding(directory) == binding and artifact_file(path) == identity,
        "Collect source binding or store changed",
    )


def collect(directory: Path, request: CollectRequest) -> CollectReceipt:
    """Publish one atomic output under the receiver's owned scratch path."""
    protected_directory(directory, os.geteuid(), 0o077)
    binding = require_collection_owner(directory, request)
    root, run_id = Path(binding.workspace), binding.run_id
    path = artifact_source_path(root, run_id)
    identity = artifact_file(path)
    require(identity is not None, "Collect source journal is unavailable")
    assert identity is not None

    def confirm_source() -> None:
        _check_source(directory, binding, path, identity)

    if request.result is None:
        assert request.window is not None
        with current_database().runs.collect_artifacts(root, run_id, request.window) as (
            page,
            chunks,
        ):
            return _artifact_output(directory, request, page, chunks, confirm_source)
    process = receiver_read.read_process(directory, "receiver")

    def confirm_closed() -> None:
        confirm_source()
        _closed_process_status(directory, process)

    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        confirm_closed()
        if request.purpose == "closure":
            journal = isolated_run_history.capture_closed_journal(db, root, request)
            require_cessation(directory, binding, request, journal, process)
            payload = encode_closed_journal(journal)
        else:
            window = request.window
            assert window is not None and request.seal is not None
            page = artifacts.collect_closed_artifact(
                db,
                run_id,
                window,
                request.seal,
                metadata_limit=COLLECT_HEADER_BYTES,
                run_metadata_limit=CLOSED_JOURNAL_BYTES,
            )
            with closing(artifacts.original_bytes(db, page)) as chunks:
                return _artifact_output(directory, request, page, chunks, confirm_closed)
    return _publish_collect(directory, request, payload, (), 0, confirm_closed)


def export_detached_sandbox_git(
    directory: Path, runtime_sha256: str | None, base_sha: str | None, details: list[str]
) -> None:
    binding = read_binding(directory)
    require(
        runtime_sha256 is not None
        and binding.opensandbox
        and binding.opensandbox_runtime_sha256 == runtime_sha256
        and base_sha is not None
        and base_sha == binding.base_sha
        and len(details) == 2,
        "OpenSandbox Git export differs from its binding",
    )
    assert base_sha is not None
    accepted, output = details
    target = Path(output)
    require(
        target.name == git_archive.BUNDLE_NAME
        and git_archive._SANDBOX_TEMP.fullmatch(str(target.parent)),
        "OpenSandbox Git export directory differs",
    )
    protected_directory(target.parent, os.geteuid(), 0o077)
    root = Path(binding.workspace)
    with lock(directory / "receiver.lock", wait=True):
        require(read_binding(directory) == binding, "OpenSandbox Git export binding changed")
        state = isolated_run_history.sealed_export_state(root, binding.run_id)
        outputs: tuple[str, ...]
        excluded: frozenset[str] = frozenset()
        if state is None:
            require(
                not accepted
                and (directory / "stop.json").is_file()
                and not any(
                    os.path.lexists(directory / marker)
                    for marker in (
                        "start-intent.json",
                        "start-launch.json",
                        "start-receipt.json",
                        "receiver.pid",
                        "receiver.exited",
                    )
                ),
                "OpenSandbox Git export requires proof that the stopped Runtime never started",
            )
            outputs = ()
        else:
            result = receiver_read.result_from_state(state)
            require(
                result is not None and (result.accepted_sha or "") == accepted,
                "OpenSandbox Git export requires the sealed Runtime result",
            )
            intake, authority = binding.intake, binding.terminal_authority
            require(
                intake is not None
                and authority is not None
                and programmatic(binding)
                and runtime_fingerprint(state) == intake.graph_sha256,
                "OpenSandbox Git export requires verified output scope",
            )
            assert intake is not None and authority is not None
            outputs = tuple(sorted(owned_outputs(intake.graph)))
            excluded = frozenset(authority.excluded) | frozenset(
                item.path for item in authority.supplemental
            )
        evidence = git_archive._write_bundle(
            root, base_sha, accepted or None, target, scope=outputs, excluded=excluded
        )
    print(json.dumps(asdict(evidence)))
