"""Seal a verified archive and restore the accepted Git result on the host."""

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import file_digest
from pathlib import Path
from typing import Literal

from factory.database.sqlite import artifacts
from factory.database.sqlite.isolated_run_history import publish, verify_artifacts
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.sqlite_history_repository import _inventory, document_from_connection
from factory.isolated_runs.archive_files import ArchiveFiles
from factory.isolated_runs.contracts import Record, Result, Run, WaitSpan
from factory.isolated_runs.docker import SCRATCH, Container
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchive,
    capture_git,
    restore_git_archive,
    verify_git_archive,
)
from factory.isolated_runs.opensandbox_contracts import OpenSandboxCommandError, SandboxResource
from factory.isolated_runs.project import run_directory
from factory.isolated_runs.receiver import _result
from factory.isolated_runs.run_logs import LOG_NAME, CommandLog
from factory.isolated_runs.scheduler import wait_totals
from factory.runtime.history import report_history
from factory.runtime.workflow_core import atomic_json, digest, graph_identity, require


class CheckEvidence(Record):
    check_id: str
    dispatch_id: str
    criterion_sha256: str
    source_sha256: str
    command_sha256: str | None
    outcome: str
    evidence: str
    evidence_sha256: str
    origin: Literal["independent", "agent", "unknown"]


class Manifest(Record):
    run_id: str
    result: Result
    git: GitArchive | None
    journal_sha256: str | None
    metrics: dict[str, object]
    review_sha256: str | None = None
    format_version: Literal[1, 2, 3] = 1
    checks: tuple[CheckEvidence, ...] = ()
    missing: tuple[str, ...] = ()
    diagnostic_sha256: str | None = None
    waits: dict[str, dict[str, float | int | None]] | None = None
    loss_snapshot: dict[str, object] | None = None
    run_wait_intervals: tuple[WaitSpan, ...] | None = None
    worker_wait_intervals: dict[str, tuple[WaitSpan, ...]] | None = None

    @property
    def identity(self) -> str:
        excluded = {"metrics"}
        # Earlier archive identities were sealed before the interval fields existed.
        if self.run_wait_intervals is None:
            excluded.add("run_wait_intervals")
        if self.worker_wait_intervals is None:
            excluded.add("worker_wait_intervals")
        payload = self.model_dump(mode="json", exclude=excluded)
        return digest(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def _archive_directory(root: Path, run: Run) -> Path:
    return run_directory(root, run.id) / "archive"


def _digest(path: Path) -> str:
    require(path.is_file() and not path.is_symlink(), f"Missing archived file: {path.name}")
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def _check_evidence(
    path: Path, run_id: str, result: Result, *, legacy_reports: bool = False
) -> tuple[CheckEvidence, ...]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        item = _inventory(db, run_id)
        verify_artifacts(db, run_id, item.files)
        require(_result(item.state) == result, "Archive journal terminal result differs")
        checks = []
        for _, receipt in sorted(item.state.get("executions", {}).items()):
            output = receipt["output"]
            evidence_sha = receipt.get("output_hash")
            if evidence_sha is None:
                continue
            require(item.files.get(output) == evidence_sha, "Check evidence inventory differs")
            spec = receipt["spec"]
            command = digest(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode())
            criteria = digest(
                json.dumps(
                    {
                        "node": receipt["node_id"],
                        "graph": item.state["graph"],
                        "check": spec["id"],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            )
            checks.append(
                CheckEvidence(
                    check_id=spec["id"],
                    dispatch_id=receipt["dispatch_id"],
                    criterion_sha256=criteria,
                    source_sha256=receipt["source_hash"],
                    command_sha256=command,
                    outcome=receipt["status"],
                    evidence=output,
                    evidence_sha256=evidence_sha,
                    origin="independent"
                    if "result" in receipt and "ended_at" in receipt
                    else "unknown",
                )
            )
        for dispatch, ref in sorted(item.state.get("report_index", {}).items()):
            node_id = ref["node_id"]
            output = ref["path"]
            evidence_sha = ref["sha256"]
            require(item.files.get(output) == evidence_sha, "Agent report inventory differs")
            require(
                ref["run_id"] == run_id and ref["dispatch_id"] == dispatch, "Report index differs"
            )
            if legacy_reports:
                # Reproduce only the projection sealed by a version 2 writer.
                attempt = item.state["nodes"].get(node_id)
                outcome = (
                    attempt.get("report", {}).get("outcome", "unknown") if attempt else "unknown"
                )
                criteria = source = ref["content_identity"]
            else:
                original = document_from_connection(db, run_id, output, evidence_sha, "report")
                archived = report_history.verify_document(
                    ref, artifacts.read(db, run_id, output, evidence_sha), original
                )
                report = archived["report"]
                assignment = archived["assignment"]
                outcome = report["outcome"]
                source = report["source_hash"]
                criteria = graph_identity(
                    {
                        "task": assignment["task"],
                        "node": assignment["node"],
                        "requirements": assignment["requirements"],
                        "policy_hash": assignment["policy_hash"],
                    }
                )
            checks.append(
                CheckEvidence(
                    check_id=node_id,
                    dispatch_id=dispatch,
                    criterion_sha256=criteria,
                    source_sha256=source,
                    command_sha256=None,
                    outcome=outcome,
                    evidence=output,
                    evidence_sha256=evidence_sha,
                    origin="agent",
                )
            )
        return tuple(checks)


@contextmanager
def checked_archive(
    directory: Path,
    run_id: str,
    *,
    run: Run | None = None,
) -> Iterator[tuple[Manifest, Path]]:
    with (
        ArchiveFiles(directory) as inputs,
        tempfile.TemporaryDirectory(prefix="factory-verify-") as temp,
    ):
        copy = Path(temp)
        inputs.copy("manifest.json", copy / "manifest.json")
        archive = Manifest.model_validate_json((copy / "manifest.json").read_bytes())
        require(archive.run_id == run_id, "Archive run ID differs")
        if run is not None:
            require(archive.result == run.result, "Archive terminal outcome differs from registry")
            if run.archive_sha256 is not None:
                require(
                    archive.identity == run.archive_sha256, "Archive manifest differs from registry"
                )
        if archive.git:
            inputs.copy(BUNDLE_NAME, copy / BUNDLE_NAME)
            verify_git_archive(copy, archive.git)
            require(
                archive.git.accepted_sha == archive.result.accepted_sha,
                "Archive accepted SHA differs",
            )
            if run is not None and run.base is not None:
                require(
                    archive.git.base_sha == run.base.commit,
                    "Archive Git base differs from registry",
                )
        for name, expected in (
            ("review.sqlite3", archive.review_sha256),
            ("journal.sqlite3", archive.journal_sha256),
        ):
            if expected is None:
                continue
            require(
                all(not inputs.exists(name + suffix) for suffix in ("-wal", "-shm", "-journal")),
                f"Archive SQLite has a sidecar: {name}",
            )
            inputs.copy(name, copy / name)
            require(_digest(copy / name) == expected, f"Archive SQLite hash differs: {name}")
        if archive.format_version >= 2:
            if archive.result.outcome == "completed":
                require(
                    archive.git is not None
                    and archive.journal_sha256
                    and archive.result.accepted_sha,
                    "Successful archive lacks Git or journal",
                )
            if archive.journal_sha256 is not None:
                require(
                    _check_evidence(
                        copy / "journal.sqlite3",
                        run_id,
                        archive.result,
                        legacy_reports=archive.format_version == 2,
                    )
                    == archive.checks,
                    "Archive check receipts differ",
                )
        if archive.diagnostic_sha256:
            inputs.copy(LOG_NAME, copy / LOG_NAME)
            require(
                _digest(copy / LOG_NAME) == archive.diagnostic_sha256,
                "Archive diagnostic hash differs",
            )
            require(
                CommandLog.model_validate_json((copy / LOG_NAME).read_bytes()).run_id == run_id,
                "Archive diagnostic run identity differs",
            )
        yield archive, copy


def inspect_archive(directory: Path, run_id: str, *, run: Run | None = None) -> dict[str, object]:
    match = "not_checked" if run is None else "mismatch"
    try:
        with checked_archive(directory, run_id, run=run) as (archive, copy):
            if run is not None and run.archive_sha256:
                match = "matched"
            incomplete = archive.format_version == 1 or run is not None and not run.archive_sha256
            checks = (
                _check_evidence(copy / "journal.sqlite3", run_id, archive.result)
                if archive.format_version == 2 and archive.journal_sha256
                else archive.checks
            )
            return {
                "run_id": archive.run_id,
                "integrity": "incomplete" if incomplete else "valid",
                "registry_match": match if not incomplete or run is None else "not_checked",
                "result": archive.result.model_dump(mode="json"),
                "checks": [item.model_dump(mode="json") for item in checks],
                "missing": (
                    ["manifest identity and check bindings"]
                    if incomplete
                    else list(archive.missing)
                ),
            }
    except OSError, ValueError, sqlite3.Error:
        return {
            "run_id": run_id,
            "integrity": "invalid",
            "registry_match": match,
            "result": run.result.model_dump(mode="json") if run and run.result else None,
            "checks": [],
            "reason": "Archive identity, evidence or constituent file could not be verified",
        }


def verify(root: Path, run: Run) -> Manifest:
    with checked_archive(_archive_directory(root, run), run.id, run=run) as (manifest, _):
        return manifest


def record_docker_exit(root: Path, run: Run, metrics: dict[str, object]) -> None:
    archive = verify(root, run)
    path = _archive_directory(root, run) / "manifest.json"
    atomic_json(path, archive.model_copy(update={"metrics": metrics}).model_dump(mode="json"))


def seal(
    root: Path, run: Run, environment: Environment, resource: Resource | None
) -> tuple[str, str]:
    directory = _archive_directory(root, run)
    require(run.result is not None, "Run lacks an outcome")
    assert run.result is not None
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        require(
            not directory.is_symlink() and not manifest_path.is_symlink(), "Unsafe archive path"
        )
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        evidence = None
        journal_hash = None
        review_hash = None
        if run.journal and not run.lost_resource:
            require(resource is not None, "Live environment needed to capture the journal")
            assert resource is not None
            environment.call(resource, "backup")
            candidate = environment.directory / "journal.sqlite3"
            if isinstance(resource, SandboxResource):
                _download_journals(environment, resource)
            journal_hash = _digest(candidate)
            os.replace(candidate, directory / "journal.sqlite3")
            review = environment.directory / "review.sqlite3"
            if review.is_file():
                review_hash = _digest(review)
                os.replace(review, directory / "review.sqlite3")
        if run.prepared_at and run.base and resource is not None:
            docker = None
            sandbox = None
            if isinstance(resource, Container):
                assert environment.engine is not None
                docker = (environment.engine, resource)
            elif isinstance(resource, SandboxResource):
                assert environment.sandbox is not None
                sandbox = (environment.sandbox, resource)
            evidence = capture_git(
                resource if isinstance(resource, Path) else root,
                run.id,
                run.base.commit,
                run.result.accepted_sha,
                directory,
                docker=docker,
                sandbox=sandbox,
            )
        require(
            not run.result.accepted_sha or evidence is not None and journal_hash is not None,
            "Successful run needs its verified Git result and journal",
        )
        log_sha = None
        log_dir = directory.parent
        if (log_dir / LOG_NAME).is_file():
            with ArchiveFiles(log_dir) as diagnostics:
                base_log = directory / LOG_NAME
                if not base_log.exists():
                    diagnostics.copy(LOG_NAME, base_log)
                log_sha = _digest(base_log)
        worker_waits = Registry(root).worker_waits(run.id)
        for dispatch, intervals in run.provider_waits.items():
            worker_waits[dispatch] = (*worker_waits.get(dispatch, ()), *intervals)
        all_waits = (*run.waits, *(span for spans in worker_waits.values() for span in spans))
        manifest = Manifest(
            run_id=run.id,
            result=run.result,
            git=evidence,
            journal_sha256=journal_hash,
            metrics=run.metrics,
            waits=wait_totals(all_waits),
            run_wait_intervals=tuple(span for span in run.waits if span.reason != "provider"),
            worker_wait_intervals=worker_waits,
            loss_snapshot=run.journal_status.model_dump(mode="json", exclude={"answers"})
            if run.lost_resource and run.journal_status is not None
            else None,
            review_sha256=review_hash,
            format_version=3,
            diagnostic_sha256=log_sha,
            checks=_check_evidence(directory / "journal.sqlite3", run.id, run.result)
            if journal_hash
            else (),
            missing=("terminal journal", "Git bundle", "remote diagnostics")
            if run.lost_resource
            else (),
        )
        atomic_json(
            manifest_path,
            {**manifest.model_dump(mode="json"), "git": asdict(evidence) if evidence else None},
        )
    with checked_archive(directory, run.id, run=run) as (archive, copy):
        require(archive.format_version >= 2, "A new run requires a complete archive manifest")
        if archive.journal_sha256:
            publish(root, copy / "journal.sqlite3", run.id, run.source_branch)
        if archive.git and archive.git.accepted_sha:
            restore_git_archive(root, run.id, copy, archive.git)
        return directory.relative_to(root).as_posix(), archive.identity


def _download_journals(environment: Environment, resource: SandboxResource) -> None:
    sandbox = environment.sandbox
    assert sandbox is not None
    directory = environment.directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".transfer-", dir=directory) as temp:
        transfer = Path(temp)
        for name in ("journal.sqlite3", "review.sqlite3"):
            if name == "review.sqlite3":
                try:
                    sandbox.call(resource, ("test", "-f", f"{SCRATCH}/{name}"))
                except OpenSandboxCommandError as exc:
                    if exc.exit_code != 1:
                        raise
                    continue
            sandbox.download(resource, f"{SCRATCH}/{name}", transfer / name)
            os.replace(transfer / name, directory / name)


def read_log(root: Path, run: Run) -> CommandLog:
    directory = run_directory(root, run.id)
    if run.archive_sha256 is not None:
        with checked_archive(directory / "archive", run.id, run=run) as (manifest, copy):
            require(manifest.diagnostic_sha256, "Run has no verified command diagnostic")
            return CommandLog.model_validate_json((copy / LOG_NAME).read_bytes())
    with (
        ArchiveFiles(directory) as files,
        tempfile.TemporaryDirectory(prefix="factory-log-") as temp,
    ):
        copy_file = Path(temp) / LOG_NAME
        files.copy(LOG_NAME, copy_file)
        log = CommandLog.model_validate_json(copy_file.read_bytes())
        require(log.run_id == run.id, "Command diagnostic run identity differs")
        return log


def retro_summary(root: Path, run_id: str) -> dict[str, object] | None:
    run = Registry(root).lookup(run_id)
    if run is None or run.archive_sha256 is None:
        return None
    archive = verify(root, run)
    return {
        "outcome": archive.result.outcome,
        "waits": archive.waits,
        "run_waits": wait_totals(archive.run_wait_intervals)
        if archive.run_wait_intervals is not None
        else None,
        "worker_waits": {
            dispatch: wait_totals(intervals)
            for dispatch, intervals in archive.worker_wait_intervals.items()
        }
        if archive.worker_wait_intervals is not None
        else None,
        "check_sources": {
            source: sum(check.origin == source for check in archive.checks)
            for source in ("independent", "agent", "unknown")
        },
        "missing": archive.missing,
    }
