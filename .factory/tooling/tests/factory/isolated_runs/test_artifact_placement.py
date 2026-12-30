"""Installed Worktree receipts must leave Control unlocked while resolving Git."""

import asyncio
import io
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from threading import Event
from typing import Any, BinaryIO
from unittest.mock import patch

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite import artifacts, workflow_db
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.isolated_runs.contracts import CollectRequest, Request, Result, Run
from factory.isolated_runs.host import Host
from factory.isolated_runs.observation_sessions import Session
from factory.locations import ProjectLocations, attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.runtime.history.artifact_ref import (
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
    Descriptor,
)
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.project.test_local_config import installation_at

pytestmark = pytest.mark.level("integration")

type Worktree = tuple[Host, FactSource, ProjectLocations, ArtifactPage]


@pytest.fixture
def worktree(tmp_path: Path) -> Iterator[Worktree]:
    root = tmp_path.resolve() / "project"
    workspace = root.with_name("worktree")
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", root, *args], check=True)

    git("init", "-q", "-b", "main")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=x@example.invalid",
        "commit",
        "-qm",
        "fixture",
        "--allow-empty",
    )
    git("worktree", "add", "-q", "--detach", str(workspace), "HEAD")
    owner = attach_project(installation_at(root.with_name("install")), root)
    with use_project_store(owner):
        host = Host(root)
        source = _submit(host.registry, workspace)
        run_id = source.address.run_id
        runtime = bind_runtime(owner, workspace, run_id)
        with use_project_store(runtime), workflow_db.database(workspace):
            pass
        path = f".factory/memory/history/{run_id}/file"
        entry = ArtifactEntry(0, Descriptor(path, "attachment", None, None, digest(b"x"), None, 1))
        yield host, source, runtime, ArtifactPage(run_id, ArtifactRange(0, 1), 1, (entry,))


def _submit(registry: Registry, workspace: Path) -> FactSource:
    definition = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text(encoding="utf-8")
    run = (
        Run(
            id="run-000000000002",
            request=Request(key="artifact", task="fixture", mode="worktree"),
            definition=definition,
            definition_sha256=digest(definition.encode()),
            config_path=".factory/factory.yaml",
            mode="worktree",
            stage="queued",
            created_at=1.0,
        )
        .transition("admitted", reserved=True, resource_id=str(workspace))
        .transition("ready", prepared_at=1.0)
        .transition("started", started_at=2.0)
    )
    registry.submit(run.request, run.config_path, lambda: run)
    project_id = registry.project_id()
    assert project_id is not None
    return FactSource(
        address=RunAddress(factory_id=project_id, run_id=run.id), resource_id=str(workspace)
    )


def _closure(registry: Registry, source: FactSource) -> CollectRequest:
    result = Result(outcome="cancelled", reason="sealed")
    run = registry.change(
        source.address.run_id,
        lambda item: item.model_copy(update={"stage": "archive", "result": result}),
    )
    return CollectRequest(
        source=source,
        request_id="f" * 32,
        purpose="closure",
        result=result,
        profile_id=run.profile_id,
        collection=run.collection,
    )


def test_git_allows_an_independent_control_commit_for_live_and_terminal(worktree: Worktree) -> None:
    host, source, _, page = worktree
    registry = host.registry
    permit, _ = registry.reserve_observer(source)
    control = workflow_db.database_path(host.root, control=True)
    original = subprocess.run
    git_calls = 0

    def checked_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal git_calls
        if command[0] == "git":
            with closing(sqlite3.connect(control, timeout=0)) as rival:
                rival.execute("BEGIN EXCLUSIVE")
                rival.commit()
            git_calls += 1
        return original(command, **kwargs)

    with patch.object(subprocess, "run", side_effect=checked_run):
        before = registry.artifact_checkpoint(source)
        assert git_calls and before.next_artifact == 0
        git_calls = 0

        async def commit() -> tuple[int, bool]:
            session = Session(
                permit,
                registry,
                asyncio.get_running_loop(),
                time.monotonic,
                notify_frame=Event().set,
            )
            return await host._commit_live_file(
                session, before, page.window, page, io.BytesIO(b"x")
            )

        assert asyncio.run(commit()) == (1, False)
        assert git_calls == 0
        registry.clear_observer(permit)
        with pytest.raises(StaleCheckpoint, match="position changed"):
            registry.apply_artifact_page(
                before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
            )
        request = _closure(registry, source)
        pending = registry.reserve_terminal_collect(request)
        assert git_calls and registry.get(page.run_id).observer_pending == pending
    assert registry.artifact_checkpoint(source).next_artifact == 1


@contextmanager
def _replace(path: Path) -> Iterator[None]:
    saved = path.with_name(path.name + ".original")
    path.rename(saved)
    try:
        shutil.copyfile(saved, path)
        yield
    finally:
        saved.replace(path)


def test_same_file_replacement_is_rejected_before_collect(tmp_path: Path) -> None:
    host = Host(tmp_path)
    source = _submit(host.registry, tmp_path)
    permit, _ = host.registry.reserve_observer(source)
    before = host.registry.artifact_checkpoint(source)
    assert before.placement.same_file

    async def commit() -> None:
        session = Session(
            permit,
            host.registry,
            asyncio.get_running_loop(),
            time.monotonic,
            notify_frame=Event().set,
        )
        await host._commit_live_file(session, before, ArtifactRange(0, 1), None, None)

    with (
        _replace(workflow_db.database_path(tmp_path, control=True)),
        patch.object(artifacts, "collect") as collect,
        pytest.raises(StaleCheckpoint, match="originals changed"),
    ):
        asyncio.run(commit())
    collect.assert_not_called()


def test_live_proof_rejects_identical_replacements_and_expired_session(worktree: Worktree) -> None:
    host, source, runtime, page = worktree
    registry = host.registry
    permit, _ = registry.reserve_observer(source)
    before = registry.artifact_checkpoint(source)
    git_dir = runtime.workspace.git_dir.directory
    with use_project_store(runtime):
        original = workflow_db.database_path(runtime.workspace.root.directory)
    control = workflow_db.database_path(host.root, control=True)
    with registry.observer_writes(permit, nullcontext):
        for path in (
            runtime.workspace.root.directory / ".git",
            git_dir / "gitdir",
            git_dir / "commondir",
            runtime.control_state / "binding.json",
            runtime.state_home / "binding.json",
            original,
            control,
        ):
            error = StaleCheckpoint if path in (original, control) else Invalid
            with _replace(path), pytest.raises(error, match="changed"):
                registry.apply_artifact_page(
                    before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
                )
    registry.clear_observer(permit)
    with registry.observer_writes(permit, nullcontext), pytest.raises(StaleCheckpoint):
        registry.apply_artifact_page(
            before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
        )
    assert registry.artifact_checkpoint(source).next_artifact == 0


def test_control_is_never_recreated_by_a_pending_receipt(worktree: Worktree) -> None:
    host, source, _, page = worktree
    registry = host.registry
    before = registry.artifact_checkpoint(source)
    path = workflow_db.database_path(host.root, control=True)

    def apply() -> None:
        registry.apply_artifact_page(
            before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
        )

    saved = path.with_suffix(".original")
    path.rename(saved)
    with pytest.raises(StaleCheckpoint):
        apply()
    assert not path.exists()
    path.touch()
    with pytest.raises(StaleCheckpoint):
        apply()
    assert path.stat().st_size == 0
    saved.replace(path)
    path.write_bytes(b"")
    with pytest.raises(Invalid, match="Unsupported workflow database"):
        apply()
    assert path.stat().st_size == 0


def test_new_conflicting_project_owner_invalidates_prepared_page(worktree: Worktree) -> None:
    host, source, runtime, page = worktree
    before = host.registry.artifact_checkpoint(source)
    alias = runtime.installation.projects / ("a" * 32)
    alias.mkdir()
    duplicate = runtime.project.model_copy(update={"local_id": alias.name})
    (alias / "binding.json").write_text(duplicate.model_dump_json(), encoding="utf-8")
    with pytest.raises(Invalid, match="Conflicting"):
        host.registry.apply_artifact_page(
            before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
        )
    with workflow_db.read_only(), workflow_db.database(host.root, control=True) as db:
        assert not db.execute("SELECT 1 FROM incoming_artifacts").fetchall()


def test_late_marker_change_rolls_back_page_and_prevents_terminal_permit(
    worktree: Worktree,
) -> None:
    host, source, runtime, page = worktree
    registry = host.registry
    marker = runtime.workspace.root.directory / ".git"
    before = registry.artifact_checkpoint(source)
    stage = artifacts.stage_page

    def change(db: sqlite3.Connection, reply: ArtifactPage, stream: BinaryIO) -> int:
        end = stage(db, reply, stream)
        marker.write_bytes(b"changed")
        return end

    saved = marker.read_bytes()
    try:
        with patch.object(artifacts, "stage_page", change), pytest.raises(Invalid, match="changed"):
            registry.apply_artifact_page(
                before, source, page.window, page, io.BytesIO(b"x"), session=nullcontext()
            )
    finally:
        marker.write_bytes(saved)
    with workflow_db.read_only(), workflow_db.database(host.root, control=True) as db:
        assert not db.execute("SELECT 1 FROM incoming_artifacts").fetchall()
        assert not db.execute("SELECT 1 FROM artifact_blobs").fetchall()
    request = _closure(registry, source)
    expected = registry.artifact_checkpoint(source)
    with (
        patch.object(registry, "artifact_checkpoint", return_value=expected),
        _replace(marker),
        pytest.raises(Invalid, match="changed"),
    ):
        registry.reserve_terminal_collect(request)
    assert registry.get(page.run_id).observer_pending is None
