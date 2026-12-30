"""Prove exact terminal Git effects with disposable real checkouts and Control."""

import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.git_environment import checkout_environment
from factory.isolated_runs import git_archive, worktree
from factory.isolated_runs.binding import read_binding, read_terminal_intent
from factory.isolated_runs.contracts import (
    BranchDelivery,
    Outcome,
    PullRequestDelivery,
    Result,
    owned_outputs,
)
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchiveError,
    PrivateGitBase,
    RetainedGit,
)
from factory.isolated_runs.history import TerminalPayload, ready_result
from factory.isolated_runs.host import Host
from factory.isolated_runs.project import git
from factory.isolated_runs.publication import publish_result
from factory.isolated_runs.receiver_records import Observation
from factory.locations import resolve_project
from factory.project.profile_io import use_project_locations
from factory.review import local_snapshot
from factory.runtime import workspace
from factory.runtime.workflow_core import Invalid
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_public_intake import Intake

pytestmark = [
    pytest.mark.level("integration"),
    pytest.mark.skipif(sys.platform != "darwin", reason="uses the prepared Local macOS Host"),
]


class LostResponse(BaseException):
    """Interrupt exactly after a durable effect, without handling it as a return."""


def test_release_keeps_a_changed_payload_of_the_same_size(tmp_path: Path) -> None:
    path = tmp_path / "collect.bin"
    path.write_bytes(b"first")
    parent, original = tmp_path.stat(), path.stat()
    payload = TerminalPayload(
        path,
        (parent.st_dev, parent.st_ino),
        (
            original.st_dev,
            original.st_ino,
            original.st_size,
            original.st_ctime_ns,
            original.st_mtime_ns,
        ),
    )
    path.write_bytes(b"moved")
    with pytest.raises(Invalid, match="Terminal payload changed"):
        Host._unlink_terminal_payload(payload)
    assert path.read_bytes() == b"moved"


def git_exists(root: Path, name: str) -> bool:
    return (
        subprocess.run(
            ["git", "cat-file", "-e", name],
            cwd=root,
            env=checkout_environment(),
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
@pytest.mark.usefixtures("installed_local_capacity")
def test_private_terminal_and_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Outcome
) -> None:
    shell = LocalShell(tmp_path / "installed", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    intake = Intake(shell.home, tmp_path)
    root = intake.root
    extras = [".gitignore", "generated.txt", "removed.txt", "supplemental.txt", "excluded.txt"]
    task = intake.graph["tasks"]["label"]
    task["scope"].extend(extras)
    task["write_scope"].extend(extras)
    intake.write()
    (root / ".gitignore").write_text("excluded.txt\n")
    (root / "removed.txt").write_text("baseline")
    (root / "owner.txt").write_text("original")
    intake.commit()
    intake.approve()
    proposal = intake.propose()["id"]
    (root / "owner.txt").write_text("private starting value")
    (root / "excluded.txt").write_text("private excluded bytes")
    (root / "supplemental.txt").write_text("approved untracked test input")
    original_index = (root / ".git/index").read_bytes()
    original_heads = git(root, "for-each-ref", "refs/heads/")
    args = ("--task", proposal, "--mode", "worktree", "--include", "supplemental.txt")
    preview = intake.invoke("preview", *args)
    reply = intake.invoke(
        "submit",
        "--key",
        "terminal",
        "--accept-local-commit",
        "--snapshot",
        preview["snapshot"],
        *args,
    )
    locations = resolve_project(shell.home, root)
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        controller = Host(root)
        registry = controller.registry
        registry.admit(lambda _: 1)
        controller.tick(registry.get(reply["id"]), 0)
        run = registry.get(reply["id"])
        assert run.prepared_at and run.private_input and run.base, run.reason
        environment = Environment(root, run)
        copy = environment.reconcile()
        assert isinstance(copy, Path)
        binding = read_binding(environment.directory)
        assert binding.terminal_authority == run.terminal_authority
        supplemental = copy / "supplemental.txt"
        excluded = copy / "excluded.txt"
        owned = copy / "lib/example.dart"
        owned.write_text("changed output\n")
        owned.chmod(0o700)
        (copy / ".gitignore").write_text("generated.txt\n")
        (copy / "generated.txt").write_text("new owned output ignored by the candidate")
        (copy / "removed.txt").unlink()
        assert not excluded.exists()
        # A setup or test can leave this formerly ignored name in the disposable copy.
        excluded.write_bytes((root / "excluded.txt").read_bytes())
        markers = [
            git(copy, "hash-object", "--no-filters", "--", str(path))
            for path in (supplemental, excluded)
        ]
        assert run.intake is not None
        scope = owned_outputs(run.intake.graph)
        private = PrivateGitBase(run.private_input.preview.head, run.private_input.tree)
        if outcome == "completed":
            with pytest.raises(Invalid, match="outside owned output"):
                workspace.plan_managed_terminal(
                    copy, environment.directory, binding, scope, outcome
                )
            assert not any(git_exists(root, marker) for marker in markers)
            excluded.unlink()
            review = local_snapshot.capture(copy, base=run.base.commit, scope=sorted(scope))
            plan = workspace.plan_managed_terminal(
                copy, environment.directory, binding, scope, outcome
            )
            assert set(plan.paths) == {
                ".gitignore",
                "generated.txt",
                "removed.txt",
                "lib/example.dart",
            }
            operation = workspace._git
            ref_writes: list[str] = []

            def lose_git_response(path: Path, *args: str, **kwargs: object) -> str:
                result = operation(path, *args, **kwargs)  # type: ignore[arg-type]
                if args[0] == "update-ref":
                    ref_writes.append(args[-2])
                    raise LostResponse
                return result

            with monkeypatch.context() as faults:
                faults.setattr(workspace, "_git", lose_git_response)
                with pytest.raises(LostResponse):
                    workspace.commit_managed_candidate(copy, environment.directory, binding, plan)
                assert read_terminal_intent(environment.directory, binding) == plan
                assert Environment(root, registry.get(run.id)).reconcile() == copy
                accepted = workspace.commit_managed_candidate(
                    copy, environment.directory, binding, plan
                )
            assert ref_writes == [accepted.sha]
            assert local_snapshot.matches_checkout(review, copy, managed_commit=accepted)
            assert git(copy, "rev-list", "--parents", "-n", "1", accepted.sha).split() == [
                accepted.sha,
                run.base.commit,
            ]
            assert git(copy, "ls-tree", accepted.sha, "lib/example.dart").startswith("100755")
            next_sha = git(
                copy,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit-tree",
                plan.tree,
                "-p",
                accepted.sha,
                "-m",
                "Second child",
            )
            git(copy, "update-ref", "--no-deref", "HEAD", next_sha, accepted.sha)
            with pytest.raises(worktree.WorktreeOwnershipError, match="identity mismatch"):
                Environment(root, registry.get(run.id)).reconcile()
            git(copy, "update-ref", "--no-deref", "HEAD", accepted.sha, next_sha)
            for corrupt in ("edited", "missing"):
                if corrupt == "edited":
                    supplemental.write_text("changed input")
                else:
                    supplemental.unlink()
                with pytest.raises(
                    (Invalid, FileNotFoundError), match="input changed|supplemental"
                ):
                    workspace.verify_managed_terminal(copy, binding, plan)
                supplemental.write_bytes((root / "supplemental.txt").read_bytes())
            assert not git_exists(copy, accepted.sha + ":supplemental.txt")
            assert not git_exists(copy, accepted.sha + ":removed.txt")
            directory = environment.directory.parent / "standalone"
            replace = os.replace

            def lose_archive_response(source: str | Path, target: str | Path) -> None:
                replace(source, target)
                if Path(target).name == BUNDLE_NAME:
                    raise LostResponse

            with monkeypatch.context() as faults:
                faults.setattr(os, "replace", lose_archive_response)
                with pytest.raises(LostResponse):
                    git_archive.capture_git(
                        copy,
                        run.id,
                        run.base.commit,
                        accepted.sha,
                        directory,
                        private_base=private,
                    )
            git_evidence = git_archive.capture_git(
                copy,
                run.id,
                run.base.commit,
                accepted.sha,
                directory,
                private_base=private,
            )
        else:
            # Reach the real Host archive operation with no launched receiver for this fixture.
            run = registry.change(
                run.id,
                lambda current: current.model_copy(
                    update={
                        "stage": "archive",
                        "result": Result(outcome=outcome, reason=outcome),
                    }
                ),
            )
            controller.tick(run, 0)
            sealed = registry.get(run.id)
            receipt = ready_result(root, run.id, result_id=sealed.result_id)
            assert receipt is not None and receipt.private_start is not None
            assert receipt.result.accepted_sha is None and receipt.git.kind == "recovery"
            if outcome == "cancelled":
                assert receipt.git.tree == private.tree_sha
            recovery = f"refs/factory/runs/{run.id}/recovery"
            git(root, "update-ref", recovery, private.original_head, receipt.git.head)
            with pytest.raises(GitArchiveError):
                ready_result(root, run.id, result_id=sealed.result_id)
            git(root, "update-ref", recovery, receipt.git.head, private.original_head)
            assert ready_result(root, run.id, result_id=sealed.result_id) == receipt
            directory = environment.directory.parent / "explicit-export"
            directory.mkdir()
            authority = run.terminal_authority
            git_evidence = git_archive.export_retained_git(
                root,
                run.id,
                RetainedGit(
                    receipt.git.base,
                    private.tree_sha,
                    receipt.git.head,
                    receipt.git.tree,
                    None,
                    private,
                ),
                directory / BUNDLE_NAME,
                scope=tuple(sorted(scope)),
                excluded=frozenset(authority.excluded)
                | frozenset(item.path for item in authority.supplemental),
            )
        assert not any(git_exists(root, marker) for marker in markers)
        assert git(root, "for-each-ref", "refs/heads/") == original_heads
        assert (root / ".git/index").read_bytes() == original_index
        refs_before = git(root, "for-each-ref")
        bundles_before = set(environment.directory.parent.rglob("*.bundle"))
        with (
            patch("factory.isolated_runs.publication.remote_destination") as discover,
            patch("factory.isolated_runs.publication.ready_result") as custody,
        ):
            for delivery in (PullRequestDelivery(), BranchDelivery(branch="forbidden")):
                with pytest.raises(Invalid, match="cannot be published"):
                    publish_result(root, run.id, delivery, automatic=True)
                with pytest.raises(Invalid, match="cannot be published"):
                    publish_result(root, run.id, delivery)
            if outcome == "completed":
                # Simulate a previously scheduled delivery arriving after policy changed.
                queued = run.model_copy(
                    update={
                        "request": run.request.model_copy(
                            update={"delivery": PullRequestDelivery()}
                        )
                    }
                )
                publications = iter(((queued,),))
                with (
                    patch.object(
                        registry, "poll", side_effect=lambda **_: ([], next(publications, ()))
                    ),
                    patch.object(registry, "list", return_value=[]),
                    patch.object(registry, "admit", return_value={}),
                    patch.object(registry, "record_publication_failure") as denied,
                ):
                    controller.serve()
                denied.assert_called_once_with(run.id, "A private Worktree cannot be published")
            discover.assert_not_called()
            custody.assert_not_called()
        assert git(root, "for-each-ref") == refs_before
        assert set(environment.directory.parent.rglob("*.bundle")) == bundles_before
        if outcome == "completed":
            assert "Installed operation requires the bound Control host" in intake.invoke(
                "pr", run.id, code=1
            )
            assert "A private Worktree cannot be published" in intake.invoke(
                "branch", run.id, "forbidden", code=1
            )
            assert git(root, "for-each-ref", "refs/heads/") == original_heads
            assert (root / ".git/index").read_bytes() == original_index
        git(root, "worktree", "remove", "--force", str(copy))
        restored = tmp_path / "standalone"
        restored.mkdir()
        git(restored, "init", "-q")
        if outcome == "completed":
            assert git_archive.restore_git_archive(restored, run.id, directory, git_evidence) == (
                git_evidence.result_sha
            )
            assert (
                git(restored, "rev-parse", f"refs/factory/runs/{run.id}/accepted")
                == git_evidence.result_sha
            )
            with pytest.raises(GitArchiveError, match="private Worktree start"):
                git_archive.require_public_base(restored, git_evidence.result_sha)
        else:
            with pytest.raises(GitArchiveError, match="no accepted commit"):
                git_archive.restore_git_archive(restored, run.id, directory, git_evidence)
            git(restored, "bundle", "unbundle", str(directory / BUNDLE_NAME))
            assert not git_exists(restored, f"refs/factory/runs/{run.id}/accepted")
        git_archive.verify_git_archive(directory, git_evidence)
        result_sha = git_evidence.result_sha
        assert git(restored, "show", f"{result_sha}:owner.txt") == "private starting value"
        if outcome == "cancelled":
            assert not git_exists(restored, f"{result_sha}:generated.txt")
            assert git(restored, "show", f"{result_sha}:removed.txt") == "baseline"
            assert git(restored, "ls-tree", result_sha, "lib/example.dart").startswith("100644")
        else:
            assert git(restored, "show", f"{result_sha}:lib/example.dart") == "changed output"
            assert git(restored, "show", f"{result_sha}:generated.txt") == (
                "new owned output ignored by the candidate"
            )
            assert git(restored, "ls-tree", result_sha, "lib/example.dart").startswith("100755")
            assert not git_exists(restored, f"{result_sha}:removed.txt")
        assert not git_exists(restored, f"{result_sha}:excluded.txt")
        assert not git_exists(restored, f"{result_sha}:supplemental.txt")
        assert not any(git_exists(restored, marker) for marker in markers)


def test_shared_rejects_preexisting_ignored_file_in_owned_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = LocalShell(tmp_path / "installed", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    intake = Intake(shell.home, tmp_path)
    root = intake.root
    owned = "owned.txt"
    task = intake.graph["tasks"]["label"]
    task["scope"].append(owned)
    task["write_scope"].append(owned)
    intake.write()
    (root / ".gitignore").write_text(f"{owned}\n")
    intake.commit()
    intake.approve()
    reply = intake.submit(intake.propose()["id"])
    before = git(root, "rev-parse", "HEAD")
    (root / owned).write_text("preexisting user bytes")
    blob = git(root, "hash-object", "--no-filters", "--", owned)
    locations = resolve_project(shell.home, root)
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        host = Host(root)
        host.registry.admit(lambda _: 1)
        host.tick(host.registry.get(reply["id"]), 0)
        run = host.registry.get(reply["id"])
        assert run.result is not None and run.result.outcome == "failed"
        assert "Shared output scope overlaps preexisting untracked files" in run.result.reason
        assert run.prepared_at is None and run.started_at is None
        assert not (Environment(root, run).directory / "start.json").exists()
    assert git(root, "rev-parse", "HEAD") == before
    assert (root / owned).read_text() == "preexisting user bytes"
    assert not git_exists(root, blob)


def test_host_archive_waits_for_confirmed_cessation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = LocalShell(tmp_path / "installed", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    intake = Intake(shell.home, tmp_path)
    intake.approve()
    root = intake.root
    reply = intake.submit(intake.propose()["id"])
    locations = resolve_project(shell.home, root)
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        host = Host(root)
        host.registry.admit(lambda _: 1)
        run = host.registry.change(
            reply["id"],
            lambda item: item.model_copy(
                update={
                    "stage": "archive",
                    "journal": reply["id"],
                    "result": Result(outcome="cancelled", reason="Fixture stopped"),
                }
            ),
        )
        environment = Environment(root, run)
        with (
            patch.object(
                environment, "observe", return_value=Observation(process="unknown")
            ) as seen,
            patch("factory.isolated_runs.host.Environment", return_value=environment),
            patch.object(environment, "reconcile", return_value=root),
            patch("factory.isolated_runs.host.prepare_closure", new_callable=AsyncMock) as capture,
            patch(
                "factory.isolated_runs.host.open_verified_closure", return_value=nullcontext(None)
            ),
            patch("factory.isolated_runs.host.accept_result") as accept,
            patch.object(host, "advance") as advance,
        ):
            host.archive(run)
            capture.assert_not_called()
            accept.assert_not_called()
            advance.assert_not_called()
            seen.return_value = Observation(process="exited")
            host.archive(run)
            capture.assert_awaited_once_with(root, run, environment, root, view=seen.return_value)
            accept.assert_called_once()
            advance.assert_not_called()
