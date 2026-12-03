"""Seal a verified archive and restore the accepted Git result on the host."""

import os
from dataclasses import asdict
from hashlib import file_digest
from pathlib import Path

from factory.database.sqlite.isolated_run_history import publish
from factory.isolated_runs.contracts import Record, Result, Run
from factory.isolated_runs.docker import Container
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.git_archive import (
    GitArchive,
    capture_git,
    restore_git_archive,
    verify_git_archive,
)
from factory.isolated_runs.project import run_directory
from factory.runtime.workflow_core import atomic_json, require


class Manifest(Record):
    run_id: str
    result: Result
    git: GitArchive | None
    journal_sha256: str | None
    metrics: dict[str, object]
    review_sha256: str | None = None


def _archive_directory(root: Path, run: Run) -> Path:
    return run_directory(root, run.id) / "archive"


def _digest(path: Path) -> str:
    require(path.is_file() and not path.is_symlink(), f"Missing archived file: {path.name}")
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def verify(root: Path, run: Run) -> Manifest:
    directory = _archive_directory(root, run)
    manifest_path = directory / "manifest.json"
    require(not directory.is_symlink() and not manifest_path.is_symlink(), "Unsafe archive path")
    archive = Manifest.model_validate_json(manifest_path.read_bytes())
    require(archive.run_id == run.id and archive.result == run.result, "Archive identity mismatch")
    if archive.git:
        verify_git_archive(directory, archive.git)
    if archive.review_sha256:
        require(
            _digest(directory / "review.sqlite3") == archive.review_sha256,
            "Archive Review digest mismatch",
        )
    if archive.journal_sha256:
        journal = directory / "journal.sqlite3"
        require(_digest(journal) == archive.journal_sha256, "Archive journal digest mismatch")
        publish(root, journal, run.id, run.source_branch)
    return archive


def record_docker_exit(root: Path, run: Run, metrics: dict[str, object]) -> None:
    archive = verify(root, run)
    path = _archive_directory(root, run) / "manifest.json"
    atomic_json(path, archive.model_copy(update={"metrics": metrics}).model_dump(mode="json"))


def seal(root: Path, run: Run, environment: Environment, resource: Resource | None) -> str:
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
        if run.journal:
            require(resource is not None, "Live environment needed to capture the journal")
            assert resource is not None
            environment.call(resource, "backup")
            candidate = environment.directory / "journal.sqlite3"
            journal_hash = _digest(candidate)
            os.replace(candidate, directory / "journal.sqlite3")
            review = environment.directory / "review.sqlite3"
            if review.is_file():
                review_hash = _digest(review)
                os.replace(review, directory / "review.sqlite3")
        if run.prepared_at and run.base and resource is not None:
            docker = None
            if isinstance(resource, Container):
                assert environment.engine is not None
                docker = (environment.engine, resource)
            evidence = capture_git(
                resource if isinstance(resource, Path) else root,
                run.id,
                run.base.commit,
                run.result.accepted_sha,
                directory,
                docker=docker,
            )
        require(
            not run.result.accepted_sha or evidence is not None and journal_hash is not None,
            "Successful run needs its verified Git result and journal",
        )
        manifest = Manifest(
            run_id=run.id,
            result=run.result,
            git=evidence,
            journal_sha256=journal_hash,
            metrics=run.metrics,
            review_sha256=review_hash,
        )
        atomic_json(
            manifest_path,
            {**manifest.model_dump(mode="json"), "git": asdict(evidence) if evidence else None},
        )
    archive = verify(root, run)
    if archive.git and archive.git.accepted_sha:
        restore_git_archive(root, run.id, directory, archive.git)
    return directory.relative_to(root).as_posix()
