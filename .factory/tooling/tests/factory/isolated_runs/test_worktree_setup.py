"""Exercise private submission and preparation with the installed Local shell."""

import asyncio
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.isolated_runs import environment, worktree
from factory.isolated_runs.contracts import BranchDelivery, Run
from factory.isolated_runs.diagnostics import recover_run
from factory.isolated_runs.git_archive import GitArchiveError, package_base
from factory.isolated_runs.host import Host, _host_running
from factory.isolated_runs.observation_stream import (
    ObservationError,
    ObservationRequest,
    ReadyFrame,
    ViewFrame,
)
from factory.isolated_runs.observation_transport import ObservationSession
from factory.isolated_runs.project import git, prepare_bound_storage, run_directory
from factory.isolated_runs.publication import publish_result
from factory.locations import resolve_project
from factory.project.profile_io import use_project_locations
from factory.runtime.commands.boundary import capture_project_command
from factory.runtime.workflow_core import Invalid, relative
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import LocalShell, eventually
from tests.factory.isolated_runs.test_public_intake import Intake

pytestmark = [
    pytest.mark.level("integration"),
    pytest.mark.skipif(
        sys.platform != "darwin", reason="requires the Local macOS command boundary"
    ),
]


@pytest.mark.parametrize("setup", ["none", "success", "failure"])
@pytest.mark.usefixtures("installed_local_capacity")
def test_private_worktree_is_prepared_from_public_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str
) -> None:
    shell = LocalShell(tmp_path / "installed", tmp_path)
    shell.codex(version="0.0.0")
    monkeypatch.setenv("PATH", shell.env["PATH"])
    monkeypatch.setenv("OF_W2_PRIVATE_TEST", "synthetic-environment-secret")
    intake = Intake(shell.home, tmp_path)
    root = intake.root
    (root / ".gitignore").write_text(".env\n")
    source = root / "owner.txt"
    source.write_text("committed\n")
    if setup != "none":
        setup_file = root / "setup.sh"
        setup_file.write_text(
            "#!/bin/sh\n"
            '[ -z "${OF_W2_PRIVATE_TEST+x}" ] || exit 88\n'
            'case "$PWD" in *-factory-run-*) ;; *) exit 89 ;; esac\n'
            "[ -f private.md ] && [ ! -e .env ] || exit 90\n"
            f"exit {7 if setup == 'failure' else 0}\n"
        )
        setup_file.chmod(0o700)
        with intake.profile.open("a") as profile:
            profile.write("worktree_setup: [./setup.sh]\n")
    intake.commit()
    intake.approve()
    task = shell.invoke(root, "propose", "--file", str(intake.file))["id"]
    if setup == "success":
        approved_script = setup_file.read_bytes()
        setup_file.write_bytes(approved_script + b"# A different committed executable\n")
        intake.commit()
        denied_setup = shell.invoke(
            root,
            "submit",
            "--key",
            "changed-setup",
            "--task",
            task,
            "--mode",
            "worktree",
            "--accept-local-commit",
            code=1,
        )
        assert "command inputs differ from the approved Git profile" in denied_setup
        intake.approve()
        setup_file.write_bytes(approved_script)
        intake.commit()
        intake.approve()
    error = shell.invoke(root, "submit", "--key", "no-consent", "--task", task, code=1)
    assert "--accept-local-commit" in error
    assert shell.invoke(root, "list") == []
    source.write_text("staged\n")
    git(root, "add", "owner.txt")
    source.write_text("working\n")
    (root / ".env").write_text("excluded-marker\n")
    (root / "private.md").write_text("supplemental-marker\n")
    git_index = (root / ".git/index").read_bytes()
    head = git(root, "rev-parse", "--verify", "HEAD")
    local_heads = git(root, "for-each-ref", "refs/heads/")
    shared = [
        "/bin/sh",
        str(shell.launcher),
        "runs",
        "--workspace",
        str(root),
        "submit",
        "--key",
        "dirty-shared",
        "--task",
        task,
        "--accept-local-commit",
        "--json",
    ]
    denied = subprocess.run(shared, env=shell.env, capture_output=True, text=True, check=False)
    assert denied.returncode == 1 and '"command": "runs preview"' in denied.stdout
    options = ("--task", task, "--mode", "worktree", "--include", "private.md")
    preview = shell.invoke(root, "preview", *options)
    assert ".env" in preview["excluded"]
    assert {"owner.txt", "private.md"} <= set(preview["included"])
    assert preview["blocked"] == {}
    args = ("submit", "--key", "private", "--accept-local-commit", *options, "--snapshot")
    source.write_text("stale\n")
    stale = shell.invoke(root, *args, preview["snapshot"], code=1)
    assert "preview changed" in stale
    assert shell.invoke(root, "list") == []
    source.write_text("working\n")
    with ThreadPoolExecutor(max_workers=2) as clients:
        first, second = [
            clients.submit(shell.invoke, root, *args, preview["snapshot"]) for _ in range(2)
        ]
        public = first.result()
        assert second.result()["id"] == public["id"]
    assert public["private_start"] and public["original_head"] == head
    assert public["base"]["commit"] != head
    source.write_text("owner moved on\n")
    assert shell.invoke(root, *args, preview["snapshot"])["id"] == public["id"]
    source.write_text("working\n")
    selected = resolve_project(shell.home, root)
    assert selected is not None
    with use_project_store(selected), use_project_locations(selected):
        registry = Registry(root)
        registered = registry.get(public["id"])
        # The ordinary host refuses the unqualified worker route before creating Git resources.
        eventually(
            lambda: registry.get(registered.id).reason, lambda r: bool(r and "qualified" in r)
        )
        eventually(lambda: _host_running(root), lambda active: not active)
        shell.codex()
        forged = worktree.location(root, registered)
        assert not forged.exists()
        if setup == "none":
            forged.mkdir()
            (forged / ".git").write_text(f"gitdir: {root / '.git'}\n")
            with pytest.raises(worktree.WorktreeOwnershipError, match="identity mismatch"):
                worktree.inspect(root, registered)
            (forged / ".git").unlink()
            forged.rmdir()
        # Admit the fixture into preparation alone. No startup or model command is invoked.
        registry.admit(lambda _: 1)
        host = Host(root)
        if setup == "success":
            prepare = host.record_preparation
            advance = host.advance

            def before_setup(run: Run, phase: dict[str, object]) -> None:
                if phase["last_preparation_stage"] == "worktree-setup":
                    raise StaleCheckpoint("fixture loss before setup launch")
                prepare(run, phase)

            def after_setup(run: Run, outcome: str, **changes: object) -> Run:
                if outcome == "ready":
                    raise StaleCheckpoint("fixture loss after the successful setup receipt")
                return advance(run, outcome, **changes)

            with patch.object(
                environment, "capture_project_command", wraps=capture_project_command
            ) as physical_setup:
                with patch.object(host, "record_preparation", side_effect=before_setup):
                    host.tick(registry.get(registered.id), 0)
                physical_setup.assert_not_called()
                with patch.object(host, "advance", side_effect=after_setup):
                    host.tick(Registry(root).get(registered.id), 0)
                physical_setup.assert_called_once()
                saved = Registry(root).get(registered.id)
                assert saved.prepared_at is None and "worktree_setup" in saved.metrics
                Host(root).tick(saved, 0)
                physical_setup.assert_called_once()
        else:
            host.tick(registry.get(registered.id), 0)
        run = registry.get(registered.id)
        assert run.copy_grant is not None
        target = worktree.inspect(root, run)
        assert target is not None
        assert git(target, "branch", "--show-current") == ""
        assert git(target, "rev-parse", "HEAD") == public["base"]["commit"]
        assert target.joinpath("owner.txt").read_text() == "working\n"
        assert target.joinpath("private.md").read_text() == "supplemental-marker\n"
        assert not (target / ".env").exists()
        if setup == "none":
            assert run.prepared_at and "worktree_setup" not in run.metrics
        else:
            receipt = run.metrics["worktree_setup"]
            assert isinstance(receipt, dict)
            assert receipt["state"] == ("succeeded" if setup == "success" else "failed")
            log = run_directory(root, run.id) / "command-error.json"
            log_bytes = log.read_bytes()
            assert b"synthetic-environment-secret" not in log_bytes
            assert b"worktree-setup" in log_bytes
            assert bool(run.prepared_at) == (setup == "success")
            if setup == "failure":
                host.tick(run, 0)
                assert log.read_bytes() == log_bytes
                assert registry.get(run.id).started_at is None
                retried = recover_run(root, registry, registry.get(run.id))
                assert "worktree_setup" not in retried.metrics
        assert git(root, "for-each-ref", "refs/heads/") == local_heads
        assert (root / ".git/index").read_bytes() == git_index
        assert source.read_text() == "working\n"
        assert git(root, "rev-parse", "HEAD") == head
        with pytest.raises(Invalid, match="private Worktree run"):
            registry.require_predecessor(run.id)
        assert run.private_input is not None
        assert len(registry.list()) == 1
        assert list(root.parent.glob(root.name + "-factory-run-*")) == [target]
        with pytest.raises(GitArchiveError, match="private Worktree start"):
            package_base(root, run.private_input.commit, tmp_path / "forbidden.bundle")
        assert not (tmp_path / "forbidden.bundle").exists()
        with pytest.raises(Invalid, match="cannot be published"):
            publish_result(root, run.id, BranchDelivery(branch="forbidden"))
        captured_ref = run.private_input.ref
        wire = relative(root, ".git/" + captured_ref)
        wire.write_text(head + "\n")
        with pytest.raises(worktree.WorktreeOwnershipError, match="identity mismatch"):
            worktree.inspect(root, run)
        wire.write_text(run.private_input.commit + "\n")


@pytest.mark.parametrize(
    "case", ["clean-valid", "clean-edited", "clean-hidden", "clean-head", "private-edited"]
)
@pytest.mark.usefixtures("installed_local_capacity")
def test_reattached_worktree_checks_exact_inputs_before_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    shell = LocalShell(tmp_path / "installed", tmp_path)
    shell.codex(version="0.0.0")
    monkeypatch.setenv("PATH", shell.env["PATH"])
    intake = Intake(shell.home, tmp_path)
    root = intake.root
    script = root / "setup.sh"
    script.write_text("#!/bin/sh\nprintf 'approved fixture setup\n'\n")
    script.chmod(0o700)
    with intake.profile.open("a") as profile:
        profile.write("worktree_setup: [./setup.sh]\n")
    intake.commit()
    intake.approve()
    task = shell.invoke(root, "propose", "--file", str(intake.file))["id"]
    options: tuple[str, ...] = ("--task", task, "--mode", "worktree")
    snapshot: tuple[str, ...]
    private = case == "private-edited"
    if private:
        (root / "dirty.txt").write_text("explicit private input")
        options += ("--include", "dirty.txt")
        preview = shell.invoke(root, "preview", *options)
        snapshot = ("--snapshot", preview["snapshot"])
    else:
        snapshot = ()
    submitted = shell.invoke(
        root, "submit", "--key", "reattach-setup", "--accept-local-commit", *options, *snapshot
    )
    selected = resolve_project(shell.home, root)
    assert selected is not None
    with use_project_store(selected), use_project_locations(selected):
        registry = Registry(root)
        run_id = submitted["id"]
        eventually(
            lambda: registry.get(run_id).reason,
            lambda reason: bool(reason and "qualified" in reason),
        )
        eventually(lambda: _host_running(root), lambda active: not active)
        shell.codex()
        registry.admit(lambda _: 1)
        # Lose the controller after the actual Git create, before recording its success.
        run = registry.get(run_id)
        target = worktree.create(root, run)
        assert run.resource_id is None and not run.metrics
        if case.endswith("-edited") or case == "clean-hidden":
            (target / script.name).write_text("#!/bin/sh\nprintf 'changed fixture setup\n'\n")
        if case == "clean-hidden":
            git(target, "update-index", "--assume-unchanged", script.name)
            assert not git(target, "status", "--porcelain", "--untracked-files=all")
        if case == "clean-head":
            git(target, "commit", "--allow-empty", "-qm", "Different clean baseline")

        outputs: list[str] = []

        def run_and_record(
            argv: list[str],
            cwd: Path,
            *,
            project_root: Path,
            timeout: int,
            env: Mapping[str, str] | None,
        ) -> subprocess.CompletedProcess[str]:
            completed = capture_project_command(
                argv, cwd, project_root=project_root, timeout=timeout, env=env
            )
            outputs.append(completed.stdout)
            return completed

        with patch.object(
            environment, "capture_project_command", side_effect=run_and_record
        ) as setup:
            Host(root).tick(Registry(root).get(run_id), 0)
            saved = registry.get(run_id)
            if case == "clean-valid":
                setup.assert_called_once()
                assert outputs == ["approved fixture setup\n"]
                assert saved.prepared_at is not None
                assert saved.result is None and saved.operation == "startup"
            else:
                setup.assert_not_called()
                assert outputs == []
                assert saved.prepared_at is None
                assert "worktree_setup" not in saved.metrics
                assert saved.result is not None and saved.result.outcome == "failed"
                expected = {
                    "clean-edited": "pinned clean checkout",
                    "clean-hidden": "index hides tracked inputs",
                    "clean-head": "HEAD differs from the pinned base",
                    "private-edited": "Private Worktree input changed",
                }
                assert expected[case] in saved.result.reason
            assert saved.started_at is None


@pytest.mark.usefixtures("installed_local_capacity")
def test_installed_observation_uses_prepared_runtime_and_rejects_stale_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    shell = LocalShell(tmp_path / "approved home", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    checkout = tmp_path / "checkout space"
    checkout.mkdir()
    intake = Intake(shell.home, checkout)
    intake.approve()
    proposal = intake.propose()["id"]
    submitted = intake.invoke(
        "submit", "--accept-local-commit", "--task", proposal, "--key", "pipe"
    )
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    submitted_at = 0.0
    started = ObservationSession.started

    def record_submission(session: ObservationSession) -> None:
        nonlocal submitted_at
        started(session)
        submitted_at = time.monotonic()

    monkeypatch.setattr(ObservationSession, "started", record_submission)

    async def proof(bound: environment.Environment, resource: Path) -> None:
        source = bound.fact_source(resource)
        request = ObservationRequest(source=source, next_fact=0, lease_ms=4_000)
        opening = time.monotonic()
        async with bound.open_observation(resource, request) as session:
            try:
                ready = await session.receive()
            finally:
                if submitted_at:
                    record_property("observation_open_seconds", submitted_at - opening)
                    record_property(
                        "observation_first_frame_seconds", time.monotonic() - submitted_at
                    )
            assert isinstance(ready, ReadyFrame)
            frame = await session.receive()
            assert isinstance(frame, ViewFrame)
            assert frame.payload.control.journal is None
            assert not (bound.directory / "receiver.pid").exists()
        stale = request.model_copy(
            update={"source": source.model_copy(update={"generation": "f" * 64})}
        )
        for wrong_resource, wrong_request in ((resource, stale), (resource / "other", request)):
            async with bound.open_observation(wrong_resource, wrong_request) as session:
                with pytest.raises(ObservationError, match="binding"):
                    await session.receive()

    registry = Registry(intake.root)
    with use_project_store(selected), use_project_locations(selected):
        prepare_bound_storage(intake.root, provision=True)
        registry.admit(lambda _: 1)
        Host(intake.root).tick(registry.get(submitted["id"]), 0)
        run = registry.get(submitted["id"])
        assert run.operation == "startup"
        bound = environment.Environment(intake.root, run)
        resource = bound.reconcile()
        assert isinstance(resource, Path)
        asyncio.run(proof(bound, resource))
