from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec, patch

import pytest
import yaml
from pydantic import TypeAdapter

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.sqlite import isolated_run_history, sqlite_history_repository, workflow_db
from factory.database.sqlite.adapter import use_project_store
from factory.environment import use_environment
from factory.isolated_runs import git_archive, project, receiver_lifecycle, receiver_transfer
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import (
    BranchDelivery,
    ClosedReadBudget,
    FrozenIntake,
    Request,
    TerminalAuthority,
    owned_outputs,
)
from factory.isolated_runs.delivery import DeliveryError, deliver_branch
from factory.isolated_runs.docker import Container, DockerAdapter
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchive,
    GitArchiveError,
    PrivateGitBase,
    _capture_arguments,
    _capture_docker,
    _capture_sandbox,
    _docker_export,
    _write_capture_worker,
    capture_git,
    export_retained_git,
    package_base,
    require_public_base,
    restore_git_archive,
    retain_git_bundle,
    retain_local_git,
    verify_git_archive,
    verify_owner_git_base,
    verify_retained_git,
)
from factory.isolated_runs.hosts import HostTarget, SandboxQualificationProfile
from factory.isolated_runs.opensandbox import SandboxResource
from factory.isolated_runs.opensandbox_transfer import runtime_receiver_command
from factory.locations import resolve_project
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import use_project_locations
from factory.runtime.contracts import LockedGraph
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_core import Invalid, atomic_json, graph_identity
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.project.test_local_config import installation_at
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def git(root: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *argv],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


@pytest.mark.level("unit")
def test_detached_docker_exports_through_the_bound_runtime() -> None:
    adapter = create_autospec(DockerAdapter, instance=True)
    resource = Container(
        "run-123456abcdef",
        "a" * 64,
        "sha256:" + "b" * 64,
        True,
        "running",
        None,
        False,
        runtime_sha256="c" * 64,
    )
    evidence = GitArchive("d" * 40, "e" * 40, "f" * 40, "1" * 64, "e" * 40)
    adapter.call_runtime.return_value = json.dumps(asdict(evidence))
    assert (
        _docker_export(
            adapter,
            resource,
            evidence.base_sha,
            evidence.accepted_sha,
            "/factory-run/capture.pyz",
            "/factory-run/result.bundle",
            scope=("owned", "excluded"),
            excluded=frozenset({"excluded"}),
        )
        == evidence
    )
    adapter.call_runtime.assert_called_once_with(
        resource,
        "factory.isolated_runs.git_archive",
        evidence.base_sha,
        evidence.accepted_sha,
        "/factory-run/result.bundle",
        '[["owned", "excluded"], ["excluded"]]',
    )
    adapter.call.assert_not_called()


@pytest.mark.level("unit")
def test_detached_opensandbox_exports_through_its_bound_receiver(tmp_path: Path) -> None:
    adapter = Mock()
    resource = Mock(spec=SandboxResource)
    evidence = GitArchive("d" * 40, "e" * 40, "f" * 40, "1" * 64, "e" * 40)
    temporary = "/factory-run/overfactory-git.A12345bcde"
    adapter.call.side_effect = [temporary, json.dumps(asdict(evidence)), ""]
    bundle = tmp_path / BUNDLE_NAME
    digest = "a" * 64

    assert (
        _capture_sandbox(
            (adapter, resource),
            evidence.base_sha,
            evidence.accepted_sha,
            bundle,
            runtime_sha256=digest,
            scope=None,
            excluded=frozenset(),
        )
        == evidence
    )
    adapter.upload.assert_not_called()
    remote = f"{temporary}/{BUNDLE_NAME}"
    adapter.download.assert_called_once_with(resource, remote, bundle)
    call = adapter.call.call_args_list[1]
    assert call.args == (
        resource,
        runtime_receiver_command(
            digest,
            "--detached-runtime",
            digest,
            "export-git",
            "/factory-run",
            "d" * 40,
            "e" * 40,
            remote,
            installed=True,
        ),
    )
    assert call.kwargs == {"timeout": 120}


@pytest.mark.level("integration")
def test_sandbox_export_reads_private_managed_seal(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    root = fixture.root
    directory = tmp_path / "control"
    directory.mkdir(mode=0o700)
    destination = tmp_path / "export"
    destination.mkdir(mode=0o700)
    target = destination / BUNDLE_NAME
    base, runtime = "a" * 40, "b" * 64
    run_id = "run-123456abcdef"
    scope = WorkerScope(
        address=RunAddress(factory_id="fixture", run_id=run_id),
        resource_id="resource",
        start_attempt_id="c" * 32,
    )
    graph = TypeAdapter(LockedGraph).validate_python({**fixture.g, "sources": {}})
    intake = FrozenIntake(
        proposal_id="d" * 64,
        graph=graph,
        graph_sha256=graph_identity(graph),
        policy_sha256="e" * 64,
        source_files={},
    )
    binding = Binding(
        run_id=run_id,
        workspace=str(root),
        config_path=fixture.config["_path"],
        task=intake.proposal_id,
        mode="container",
        opensandbox=True,
        base_sha=base,
        resource_id=scope.resource_id,
        start_attempt_id=scope.start_attempt_id,
        worker_scope=scope,
        intake=intake,
        terminal_authority=TerminalAuthority(
            request_sha256="f" * 64, accept_local_commit=False, excluded=("excluded",)
        ),
    )
    start = directory / "start.json"
    atomic_json(start, binding.model_dump(mode="json"))
    with use_environment({CONTROL: str(directory)}):
        state = fixture.ledger.init(
            fixture.g, fixture.config, managed_intake_sha256=intake.graph_sha256
        )
        assert state["origin"] == "managed" and state["run_id"] == run_id
        lifecycle_graph.archive(fixture.ledger, "cancelled", "fixture closed", None)
    issued = binding.model_copy(update={"opensandbox_runtime_sha256": runtime})
    atomic_json(start, issued.model_dump(mode="json"))
    atomic_json(directory / "receiver.exited", {"exit_code": 0})

    def export(accepted: str = "") -> None:
        receiver_transfer.export_detached_sandbox_git(
            directory, runtime, base, [accepted, str(target)]
        )

    with (
        use_environment({}),
        patch.object(git_archive, "_SANDBOX_TEMP", re.compile(re.escape(str(destination)))),
        patch.object(
            git_archive, "_write_bundle", return_value=GitArchive(base, base, base, "1" * 64, None)
        ) as write,
        redirect_stdout(StringIO()),
    ):
        with pytest.raises(FileNotFoundError):
            sqlite_history_repository.archived_state(root, run_id)
        export()
        write.assert_called_once_with(
            root,
            base,
            None,
            target,
            scope=tuple(sorted(owned_outputs(graph))),
            excluded=frozenset({"excluded"}),
        )
        write.reset_mock()
        with pytest.raises(FileNotFoundError):
            sqlite_history_repository.archived_state(root, run_id)
        with pytest.raises(ValueError, match="sealed Runtime result"):
            export("a" * 40)
        with (
            patch.object(
                isolated_run_history,
                "ClosedReadBudget",
                return_value=ClosedReadBudget(bytes_left=1),
            ),
            pytest.raises(ValueError, match="metadata budget"),
        ):
            export()
        # Even with no start markers, a foreign closed row cannot prove pre-start.
        (directory / "receiver.exited").unlink()
        atomic_json(directory / "stop.json", {"reason": "owner cancelled"})
        with workflow_db.database(root) as db:
            db.execute("UPDATE runs SET current=0 WHERE run_id=?", (run_id,))
        other = "run-111111111111"
        foreign_scope = scope.model_copy(
            update={"address": RunAddress(factory_id="fixture", run_id=other)}
        )
        foreign = issued.model_copy(update={"run_id": other, "worker_scope": foreign_scope})
        atomic_json(start, foreign.model_dump(mode="json"))
        with pytest.raises(ValueError, match="does not belong"):
            export()
        atomic_json(start, issued.model_dump(mode="json"))
        with workflow_db.database(root) as db:
            db.execute("UPDATE runs SET sha256=? WHERE run_id=?", ("b" * 64, run_id))
        with pytest.raises(ValueError, match="digest mismatch"):
            export()
        with workflow_db.database(root) as db:
            db.execute("UPDATE runs SET sha256=NULL WHERE run_id=?", (run_id,))
        with pytest.raises(ValueError, match="not sealed"):
            export()
        with workflow_db.database(root) as db:
            db.execute("UPDATE runs SET current=1 WHERE run_id=?", (run_id,))
        with pytest.raises(ValueError, match="not sealed"):
            export()
        write.assert_not_called()


@pytest.mark.level("unit")
def test_batch_object_body_must_reach_declared_length() -> None:
    oid = "a" * 64
    partial = BytesIO(f"{oid} blob 100\nshort\n".encode("ascii"))
    with pytest.raises(GitArchiveError, match="ended prematurely"):
        git_archive._check_object_stream(partial, (oid,))


@pytest.mark.level("integration")
class ArchiveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name).resolve(strict=True)
        self.source = self.home / "source"
        self.source.mkdir()
        self.archive = self.home / "archive"
        git(self.source, "init", "--initial-branch=main")
        git(self.source, "config", "user.name", "Test")
        git(self.source, "config", "user.email", "test@example.invalid")
        (self.source / "removed").write_text("base", encoding="utf-8")
        (self.source / "retained").write_text("base", encoding="utf-8")
        (self.source / ".gitignore").write_text("ignored\n", encoding="utf-8")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "base")
        self.base = git(self.source, "rev-parse", "HEAD")

    def _commit_example(self) -> Path:
        example = self.source / ".factory" / ".env.example"
        example.parent.mkdir()
        example.write_bytes((FACTORY_ROOT / ".env.example").read_bytes())
        git(self.source, "add", str(example))
        git(self.source, "commit", "-m", "add shipped example")
        return example

    def test_cancelled_prepared_opensandbox_exports_only_proven_unstarted_base(self) -> None:
        directory = self.home.resolve() / "control"
        directory.mkdir(mode=0o700)
        self.archive.mkdir(mode=0o700)
        digest = "e" * 64
        binding = Binding(
            run_id="run-123456abcdef",
            workspace=str(self.source.resolve()),
            config_path="method:factory.yaml",
            task="fixture",
            mode="container",
            opensandbox=True,
            base_sha=self.base,
            opensandbox_runtime_sha256=digest,
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        output = self.archive.resolve() / BUNDLE_NAME
        with patch.object(git_archive, "_SANDBOX_TEMP", re.compile(re.escape(str(output.parent)))):
            with self.assertRaisesRegex(ValueError, "never started"):
                receiver_transfer.export_detached_sandbox_git(
                    directory, digest, self.base, ["", str(output)]
                )
            observation = receiver_lifecycle.stop(directory, "Owner cancelled before start")
            self.assertTrue(observation.stop_applied)
            self.assertEqual(observation.process, "unstarted")
            self.assertIsNone(observation.journal)

            intent = directory / "start-intent.json"
            atomic_json(intent, {"unresolved": True})
            with self.assertRaisesRegex(ValueError, "never started"):
                receiver_transfer.export_detached_sandbox_git(
                    directory, digest, self.base, ["", str(output)]
                )
            intent.unlink()

            (self.source / "retained").write_text("outside result", encoding="utf-8")
            with redirect_stdout(StringIO()) as stdout:
                receiver_transfer.export_detached_sandbox_git(
                    directory, digest, self.base, ["", str(output)]
                )
        receipt = GitArchive(**json.loads(stdout.getvalue()))
        self.assertIsNone(receipt.accepted_sha)
        self.assertEqual(receipt.base_sha, self.base)
        self.assertEqual(receipt.tree_sha, git(self.source, "rev-parse", "HEAD^{tree}"))
        verify_git_archive(self.archive, receipt)

    def test_remote_capture_worker_runs_without_the_factory_installation(self) -> None:
        (self.source / "retained").write_text("accepted", encoding="utf-8")
        git(self.source, "commit", "-am", "accepted")
        accepted = git(self.source, "rev-parse", "HEAD")
        worker = self.home / "capture.pyz"
        _write_capture_worker(worker)
        self.archive.mkdir()
        output = subprocess.run(
            [
                sys.executable,
                "-I",
                str(worker),
                self.base,
                accepted,
                str(self.archive / BUNDLE_NAME),
                "[null, []]",
            ],
            cwd=self.source,
            env={**os.environ, "GIT_DIR": str(self.home / "unrelated.git")},
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        receipt = GitArchive(**json.loads(output.stdout))
        verify_git_archive(self.archive, receipt)
        self.assertEqual(receipt.accepted_sha, accepted)

    def _owner(self) -> Path:
        owner = self.home / "owner"
        git(self.source, "clone", "--no-local", str(self.source), str(owner))
        return owner

    def _dirty_outputs(self) -> tuple[str, ...]:
        (self.source / "retained").write_text("updated")
        (self.source / "retained").chmod(0o755)
        (self.source / "removed").unlink()
        (self.source / "ignored").write_text("authorized even if ignored")
        git(self.source, "add", "-f", "ignored")
        (self.source / "foreign").write_text("another task")
        (self.source / "excluded").write_text("private fixture")
        return ("retained", "removed", "ignored", "excluded")

    def _assert_recovery_tree(self, root: Path, result: str) -> None:
        self.assertEqual(
            git(root, "ls-tree", "--name-only", result), ".gitignore\nignored\nretained"
        )
        self.assertEqual(git(root, "show", f"{result}:ignored"), "authorized even if ignored")
        self.assertTrue(git(root, "ls-tree", result, "retained").startswith("100755 blob "))
        self.assertEqual(git(root, "rev-list", "--parents", "-n1", result), f"{result} {self.base}")

    def test_retain_local_recovery_survives_source_loss_and_git_maintenance(self) -> None:
        owner = self._owner()
        scope = self._dirty_outputs()
        excluded = frozenset({"excluded"})
        staged = (self.source / ".git/index").read_bytes()
        with self.assertRaisesRegex(GitArchiveError, "verified output scope"):
            retain_local_git(owner, "cancel", self.source, self.base, None, scope=None)
        self.assertEqual(git(owner, "for-each-ref", "refs/factory"), "")
        retained = retain_local_git(
            owner, "cancel", self.source, self.base, None, scope=scope, excluded=excluded
        )
        self.assertEqual(
            retain_local_git(
                owner, "cancel", self.source, self.base, None, scope=scope, excluded=excluded
            ),
            retained,
        )
        self.assertEqual((self.source / ".git/index").read_bytes(), staged)
        self.assertEqual(
            git(owner, "for-each-ref", "--format=%(refname)", "refs/factory/runs/cancel"),
            "refs/factory/runs/cancel/base\nrefs/factory/runs/cancel/recovery",
        )
        with self.assertRaisesRegex(GitArchiveError, "conflicts"):
            retain_local_git(owner, "cancel", self.source, self.base, self.base, scope=())
        self.source.rename(self.home / "disconnected")
        git(owner, "gc", "--prune=now")
        self.assertEqual(
            verify_retained_git(owner, "cancel", retained, scope=scope, excluded=excluded), retained
        )
        self._assert_recovery_tree(owner, retained.result_sha)
        self.assertFalse(list(self.home.rglob(BUNDLE_NAME)))

        accepted = "refs/factory/runs/cancel/accepted"
        with self.assertRaisesRegex(GitArchiveError, "recovery-only"):
            require_public_base(owner, retained.result_sha)
        with self.assertRaisesRegex(GitArchiveError, "recovery-only"):
            package_base(owner, retained.result_sha, self.home / "must-not-exist.bundle")
        self.assertFalse((self.home / "must-not-exist.bundle").exists())
        self.assertEqual(git(owner, "for-each-ref", accepted), "")

        recovery = "refs/factory/runs/cancel/recovery"
        git(owner, "update-ref", recovery, self.base, retained.result_sha)
        with self.assertRaisesRegex(GitArchiveError, "ref is missing, changed"):
            verify_retained_git(owner, "cancel", retained, scope=scope, excluded=excluded)
        git(owner, "symbolic-ref", recovery, "refs/factory/runs/cancel/base")
        with self.assertRaisesRegex(GitArchiveError, "direct ref"):
            verify_retained_git(owner, "cancel", retained, scope=scope, excluded=excluded)

    def test_first_linked_worktree_acceptance_preserves_owner_object_bytes(self) -> None:
        owner = self._owner()
        git(owner, "config", "user.name", "Fixture")
        git(owner, "config", "user.email", "fixture@example.invalid")
        linked = self.home / "linked-writer"
        git(owner, "worktree", "add", "--detach", str(linked), self.base)
        (linked / "retained").write_text("accepted linked output")
        git(linked, "commit", "-am", "real linked worktree result")
        result = git(linked, "rev-parse", "HEAD")
        self.assertNotEqual(result, self.base)
        self.assertEqual(git(owner, "cat-file", "-t", result), "commit")
        self.assertEqual(git(owner, "for-each-ref", "refs/factory"), "")
        before = self._object_bytes(owner)

        retained = retain_local_git(
            owner, "linked-result", linked, self.base, result, scope=("retained",)
        )

        self.assertEqual(retained.accepted_sha, result)
        self.assertEqual(
            git(owner, "rev-parse", "refs/factory/runs/linked-result/accepted"), result
        )
        self.assertEqual(
            verify_retained_git(owner, "linked-result", retained, scope=("retained",)), retained
        )
        self.assertEqual(self._object_bytes(owner), before)

    @unittest.skipUnless(os.name == "posix", "POSIX alternate-path delimiters")
    def test_separated_source_with_git_alternate_path_delimiters(self) -> None:
        owner = self._owner()
        parent = self.home / 'parent:with "quotes" and \\backslash'
        parent.mkdir()
        source = self.source.rename(parent / "writer")
        (source / "retained").write_text("accepted writer output")
        git(source, "commit", "-am", "accepted separate result")
        result = git(source, "rev-parse", "HEAD")

        base_bundle = self.home / "base.bundle"
        self.assertEqual(
            package_base(source, self.base, base_bundle), git(owner, "rev-parse", "HEAD^{tree}")
        )
        accepted = retain_local_git(
            owner, "separate-accepted", source, self.base, result, scope=("retained",)
        )
        self.assertEqual(accepted.accepted_sha, result)
        self.assertEqual(git(owner, "show", f"{result}:retained"), "accepted writer output")

        (source / "retained").write_text("unfinished writer output")
        recovery = retain_local_git(
            owner, "separate-recovery", source, self.base, None, scope=("retained",)
        )
        self.assertEqual(
            git(owner, "show", f"{recovery.result_sha}:retained"), "unfinished writer output"
        )
        self.assertEqual(
            verify_retained_git(owner, "separate-recovery", recovery, scope=("retained",)),
            recovery,
        )

    def test_present_commit_with_incomplete_closure_blocks_ref_retention(self) -> None:
        owner = self._owner()
        (self.source / "retained").write_text("accepted result with missing owner tree")
        git(self.source, "commit", "-am", "new source output")
        result = git(self.source, "rev-parse", "HEAD")
        loose = Path(result[:2]) / result[2:]
        target = owner / ".git/objects" / loose
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(self.source / ".git/objects" / loose, target)
        self.assertEqual(git(owner, "cat-file", "-t", result), "commit")
        before = self._object_bytes(owner)

        with self.assertRaisesRegex(GitArchiveError, "Git (diff-tree|rev-parse|rev-list) failed"):
            retain_local_git(
                owner, "incomplete", self.source, self.base, result, scope=("retained",)
            )

        self.assertEqual(git(owner, "for-each-ref", "refs/factory"), "")
        self.assertEqual(self._object_bytes(owner), before)

    def _object_bytes(self, owner: Path) -> dict[Path, bytes]:
        objects = owner / ".git/objects"
        return {
            path.relative_to(objects): path.read_bytes()
            for path in objects.rglob("*")
            if path.is_file()
        }

    def test_prepared_ref_transaction_aborts_same_oid_symbolic_base(self) -> None:
        owner = self._owner()
        run_id = "prepared"
        base_ref = f"refs/factory/runs/{run_id}/base"
        git(owner, "update-ref", base_ref, self.base)
        read_edits = git_archive._retained_ref_edits
        exchange = git_archive._ref_exchange
        acknowledged: list[str] = []
        children: list[subprocess.Popen[str]] = []

        def race(
            root: Path, run: str, evidence: git_archive.RetainedGit, *, create_missing: bool
        ) -> list[str]:
            edits = read_edits(root, run, evidence, create_missing=create_missing)
            if not acknowledged:
                git(root, "symbolic-ref", base_ref, "refs/heads/main")
            return edits

        def observe(child: subprocess.Popen[str], request: str, ack: str) -> None:
            children.append(child)
            exchange(child, request, ack)
            acknowledged.append(ack)

        with (
            patch.object(git_archive, "_retained_ref_edits", race),
            patch.object(git_archive, "_ref_exchange", observe),
            self.assertRaisesRegex(GitArchiveError, "requires a direct ref"),
        ):
            retain_local_git(owner, run_id, self.source, self.base, self.base, scope=())

        self.assertEqual(acknowledged, ["start", "prepare", "abort"])
        self.assertEqual(len(set(children)), 1)
        self._assert_ref_child_closed(children[0])
        self.assertEqual(git(owner, "symbolic-ref", base_ref), "refs/heads/main")
        self.assertEqual(git(owner, "for-each-ref", f"refs/factory/runs/{run_id}/accepted"), "")

    def test_retention_replays_when_commit_acknowledgement_is_lost(self) -> None:
        owner = self._owner()
        run_id = "lost-ack"
        exchange = git_archive._ref_exchange
        children: list[subprocess.Popen[str]] = []

        def lose_ack(child: subprocess.Popen[str], request: str, ack: str) -> None:
            exchange(child, request, ack)
            if ack == "commit":
                children.append(child)
                raise GitArchiveError("fixture lost the commit acknowledgement")

        with (
            patch.object(git_archive, "_ref_exchange", lose_ack),
            self.assertRaisesRegex(GitArchiveError, "lost the commit acknowledgement"),
        ):
            retain_local_git(owner, run_id, self.source, self.base, None, scope=())

        self.assertEqual(len(children), 1)
        self._assert_ref_child_closed(children[0])
        refs_at_cut = git(owner, "for-each-ref", f"refs/factory/runs/{run_id}")
        self.assertEqual(len(refs_at_cut.splitlines()), 2)
        packs_at_cut = sorted((owner / ".git/objects/pack").iterdir())
        retained = retain_local_git(owner, run_id, self.source, self.base, None, scope=())
        self.assertEqual(verify_retained_git(owner, run_id, retained, scope=()), retained)
        self.assertEqual(git(owner, "for-each-ref", f"refs/factory/runs/{run_id}"), refs_at_cut)
        self.assertEqual(sorted((owner / ".git/objects/pack").iterdir()), packs_at_cut)

    def test_retention_reports_post_commit_ref_drift_without_undoing_refs(self) -> None:
        owner = self._owner()
        run_id = "drift"
        result_ref = f"refs/factory/runs/{run_id}/recovery"
        base_ref = f"refs/factory/runs/{run_id}/base"
        exchange = git_archive._ref_exchange

        def drift(child: subprocess.Popen[str], request: str, ack: str) -> None:
            exchange(child, request, ack)
            if ack == "commit":
                self.assertTrue(git(owner, "rev-parse", result_ref))
                git(owner, "symbolic-ref", result_ref, base_ref)

        with (
            patch.object(git_archive, "_ref_exchange", drift),
            self.assertRaisesRegex(GitArchiveError, "requires a direct ref"),
        ):
            retain_local_git(owner, run_id, self.source, self.base, None, scope=())

        self.assertEqual(git(owner, "symbolic-ref", result_ref), base_ref)
        self.assertEqual(git(owner, "rev-parse", base_ref), self.base)

    def _assert_ref_child_closed(self, child: subprocess.Popen[str]) -> None:
        self.assertIsNotNone(child.poll())
        assert child.stdin is not None and child.stdout is not None
        self.assertTrue(child.stdin.closed)
        self.assertTrue(child.stdout.closed)

    def test_exact_no_change_recovery_and_explicit_export(self) -> None:
        owner = self._owner()
        retained = retain_local_git(owner, "recovery", self.source, self.base, None, scope=())
        self.assertIsNone(retained.accepted_sha)
        self.assertNotEqual(retained.result_sha, self.base)
        self.assertEqual(retained.tree_sha, retained.base_tree_sha)
        self.assertEqual(
            git(owner, "rev-list", "--parents", "-n1", retained.result_sha),
            f"{retained.result_sha} {self.base}",
        )
        self.archive.mkdir()
        evidence = export_retained_git(
            owner, "recovery", retained, self.archive / BUNDLE_NAME, scope=()
        )
        verify_git_archive(self.archive, evidence)
        (self.archive / BUNDLE_NAME).unlink()
        self.assertEqual(verify_retained_git(owner, "recovery", retained, scope=()), retained)

        accepted = retain_local_git(owner, "noop", self.source, self.base, self.base, scope=())
        self.assertEqual(accepted.accepted_sha, self.base)
        require_public_base(owner, accepted.result_sha)
        git(owner, "gc", "--prune=now")
        pack_dir = owner / ".git/objects/pack"
        pack_dir.rename(self.home / "unavailable-pack")
        with self.assertRaises(GitArchiveError):
            verify_retained_git(owner, "recovery", retained, scope=())

    def test_owner_custody_uses_common_objects_and_rejects_profile_drift_before_writes(
        self,
    ) -> None:
        owner = self._owner()
        linked = self.home / "linked"
        git(owner, "worktree", "add", "--detach", str(linked), self.base)
        git(owner, "config", "remote.origin.promisor", "false")
        expected_tree = git(owner, "rev-parse", "HEAD^{tree}")
        self.assertEqual(verify_owner_git_base(linked, self.base), expected_tree)
        committed = retain_local_git(linked, "existing", linked, self.base, self.base, scope=())
        before = git(owner, "show-ref")
        pack_directory = owner / ".git/objects/pack"
        existing_packs = sorted(pack_directory.iterdir())
        git(owner, "config", "--unset", "remote.origin.promisor")

        for name, value, error in (
            ("remote.origin.promisor", "true", "self-contained"),
            ("remote.origin.promisor", "invalid", "Cannot inspect"),
            ("extensions.partialClone", "origin", "self-contained"),
        ):
            with self.subTest(name=name, value=value):
                git(owner, "config", name, value)
                with self.assertRaisesRegex(GitArchiveError, error):
                    verify_retained_git(linked, "existing", committed, scope=())
                with self.assertRaisesRegex(GitArchiveError, error):
                    retain_local_git(linked, "rejected", linked, self.base, None, scope=())
                git(owner, "config", "--unset", name)
        for marker in (
            owner / ".git/objects/info/alternates",
            owner / ".git/shallow",
            pack_directory / "fixture.promisor",
        ):
            with self.subTest(marker=marker.name):
                marker.write_text(self.base + "\n" if marker.name == "shallow" else "")
                with self.assertRaisesRegex(GitArchiveError, "self-contained"):
                    verify_owner_git_base(owner, self.base)
                with self.assertRaisesRegex(GitArchiveError, "self-contained"):
                    retain_local_git(linked, "rejected", linked, self.base, None, scope=())
                marker.unlink()
        self.assertEqual(git(owner, "show-ref"), before)
        self.assertEqual(sorted(pack_directory.iterdir()), existing_packs)
        self.assertEqual(verify_retained_git(linked, "existing", committed, scope=()), committed)

    def test_retained_git_requires_exact_reachable_blob_bytes(self) -> None:
        root = self.source
        (root / "retained").write_bytes(b"a" * 250_000)
        git(root, "commit", "-am", "accepted")
        result = git(root, "rev-parse", "HEAD")
        evidence = retain_local_git(root, "run", root, self.base, result, scope=("retained",))

        def verify() -> None:
            self.assertEqual(
                verify_retained_git(root, "run", evidence, scope=("retained",)), evidence
            )

        def loose(oid: str) -> Path:
            return root / ".git/objects" / oid[:2] / oid[2:]

        verify()
        blob = loose(git(root, "rev-parse", "HEAD:retained"))
        original = blob.read_bytes()
        (root / "unrelated").write_bytes(b"b" * 250_000)
        other = loose(git(root, "hash-object", "-w", "unrelated"))
        substitute = other.read_bytes()
        other.rename(self.home / "outside")
        other.write_bytes(substitute[:4])
        verify()  # Unreachable damage is outside the result's custody.
        blob.rename(self.home / "original")
        with self.assertRaises(GitArchiveError):
            verify()
        blob.write_bytes(original[:4])
        with self.assertRaises(GitArchiveError):
            verify()
        blob.write_bytes(substitute)
        self.assertEqual(git(root, "cat-file", "-s", "HEAD:retained"), "250000")
        with self.assertRaises(GitArchiveError):
            verify()
        blob.write_bytes(original)
        verify()

    def test_owner_base_preflight_rejects_missing_historical_object_before_import(self) -> None:
        historical_blob = git(self.source, "rev-parse", f"{self.base}:retained")
        (self.source / "retained").write_text("approved base with changed historical blob")
        (self.source / "removed").write_text(
            "changed too, so the historical blob is not in the tip"
        )
        git(self.source, "commit", "-am", "approved base")
        base = git(self.source, "rev-parse", "HEAD")
        owner = self._owner()
        # Keep the owner's objects loose so exactly one historical blob can disappear.
        loose = self.home / "loose-owner"
        git(owner, "clone", "--no-hardlinks", str(self.source), str(loose))
        objects = loose / ".git/objects"
        history = objects / historical_blob[:2] / historical_blob[2:]
        history.rename(self.home / "missing-historical-object")
        self.assertEqual(
            git(loose, "rev-parse", f"{base}^{{tree}}"), git(owner, "rev-parse", "HEAD^{tree}")
        )
        existing_packs = sorted((objects / "pack").iterdir())
        with self.assertRaisesRegex(GitArchiveError, "missing blob"):
            verify_owner_git_base(loose, base)
        (self.source / "retained").write_text("candidate")
        git(self.source, "commit", "-am", "candidate")
        candidate = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(GitArchiveError, "missing blob"):
            retain_local_git(loose, "blocked", self.source, base, candidate, scope=("retained",))
        self.assertEqual(sorted((objects / "pack").iterdir()), existing_packs)
        self.assertEqual(git(loose, "for-each-ref", "refs/factory"), "")

    def test_received_public_result_remains_an_exact_local_chain_base(self) -> None:
        owner = self._owner()
        (self.source / "retained").write_text("upstream accepted change")
        git(self.source, "commit", "-am", "upstream")
        upstream = git(self.source, "rev-parse", "HEAD")
        self.archive.mkdir()
        bundle = self.archive / BUNDLE_NAME
        report = git_archive._write_bundle(self.source, self.base, upstream, bundle)
        evidence = retain_git_bundle(
            owner,
            "upstream",
            bundle,
            report,
            base_sha=self.base,
            accepted_sha=upstream,
            scope=("retained",),
        )
        bundle.unlink()
        self.source.rename(self.home / "disconnected")
        git(owner, "gc", "--prune=now")
        self.assertEqual(
            verify_retained_git(owner, "upstream", evidence, scope=("retained",)), evidence
        )
        require_public_base(owner, upstream)
        git(owner, "checkout", "--detach", upstream)
        self.assertEqual((owner / "retained").read_text(), "upstream accepted change")
        git(owner, "config", "user.name", "Fixture")
        git(owner, "config", "user.email", "fixture@example.invalid")
        (owner / "removed").unlink()
        git(owner, "commit", "-am", "downstream")
        downstream = git(owner, "rev-parse", "HEAD")
        child = retain_local_git(owner, "child", owner, upstream, downstream, scope=("removed",))
        self.assertEqual(child.base_sha, upstream)
        self.assertEqual(child.accepted_sha, downstream)
        self.assertEqual(git(owner, "ls-tree", "--name-only", downstream), ".gitignore\nretained")
        require_public_base(owner, downstream)

    def test_installed_container_intake_rejects_predecessor_and_delivery_before_launch(
        self,
    ) -> None:
        installation = installation_at(self.home / "installed")
        config = installation.method / "factory.yaml"
        settings = yaml.safe_load(config.read_text())
        image = "example.invalid/fixture:local"
        settings["execution"]["container"] = {"image": image}
        config.write_text(yaml.safe_dump(settings))
        intake = Intake(installation, self.home)
        intake.approve()
        proposal = intake.propose()["id"]
        parent = intake.submit(proposal)["id"]
        target = HostTarget(
            name="qualified",
            origin="https://127.0.0.1:8443",
            key_env="G_FIXTURE_UNUSED",
            qualification=SandboxQualificationProfile(
                exchange_root=str(self.home),
                image=image,
                image_id=f"sha256:{'a' * 64}",
            ),
        )
        locations = resolve_project(installation, intake.root)
        assert locations is not None
        before = git(intake.root, "show-ref")
        with (
            use_project_store(locations),
            use_project_locations(locations),
            patch("factory.isolated_runs.binding.sys", SimpleNamespace(platform="linux")),
            patch("factory.isolated_runs.docker.DockerAdapter") as docker,
            patch("factory.isolated_runs.sandbox_qualification.SandboxQualification") as sandbox,
            patch.object(project, "select_host") as select_host,
        ):
            for host in (None, target):
                route = "OpenSandbox" if host is not None else "Docker"
                for requested in (
                    {"predecessor": parent},
                    {"delivery": BranchDelivery(branch="fixture")},
                ):
                    with self.subTest(host=host, requested=requested):
                        request = Request.model_validate(
                            {
                                "key": "deny-unowned",
                                "task": proposal,
                                "mode": "container",
                                "accept_local_commit": True,
                                "host": host.name if host else None,
                                **requested,
                            }
                        )
                        with self.assertRaisesRegex(
                            Invalid, f"EXECUTION_ROUTE_UNAVAILABLE: Installed {route}"
                        ):
                            project._submit(intake.root, config, request, proposal)
            select_host.assert_not_called()
            docker.assert_not_called()
            sandbox.assert_not_called()
        self.assertEqual(git(intake.root, "show-ref"), before)

    def test_private_local_retention_reuses_input_pin_and_blocks_public_lineage(self) -> None:
        git(self.source, "commit", "--allow-empty", "-m", "private input")
        private = git(self.source, "rev-parse", "HEAD")
        private_tree = git(self.source, "rev-parse", "HEAD^{tree}")
        git(self.source, "update-ref", "refs/factory/input/worktree/private", private)
        git(self.source, "checkout", "--detach", private)
        git(self.source, "update-ref", "refs/heads/main", self.base, private)
        (self.source / "retained").write_text("private recovery")
        retained = retain_local_git(
            self.source,
            "private",
            self.source,
            private,
            None,
            scope=("retained",),
            private_base=PrivateGitBase(self.base, private_tree),
        )
        self.assertEqual(
            git(self.source, "for-each-ref", "--format=%(refname)", "refs/factory"),
            "refs/factory/input/worktree/private\nrefs/factory/runs/private/recovery",
        )
        for candidate in (private, retained.result_sha):
            with self.assertRaisesRegex(GitArchiveError, "private Worktree"):
                require_public_base(self.source, candidate)
        git(self.source, "checkout", "main", "--force")
        git(self.source, "gc", "--prune=now")
        self.assertEqual(
            verify_retained_git(self.source, "private", retained, scope=("retained",)),
            retained,
        )

    def test_receive_rejects_history_and_scope_before_pinning_or_importing(self) -> None:
        owner = self._owner()
        self.archive.mkdir()
        path = self.archive / BUNDLE_NAME
        (self.source / "foreign").write_text("appears in forbidden parent")
        git(self.source, "add", "foreign")
        git(self.source, "commit", "-m", "foreign")
        foreign = git(self.source, "rev-parse", "HEAD")
        git(self.source, "rm", "foreign")
        git(self.source, "commit", "-m", "restore the permitted tree")
        hidden_parent = git(self.source, "rev-parse", "HEAD")
        tree = git(self.source, "rev-parse", "HEAD^{tree}")
        merge = git(self.source, "commit-tree", tree, "-p", self.base, "-p", foreign, "-m", "merge")
        for child in (hidden_parent, merge, self.base):
            with self.subTest(child=child):
                git_archive._bundle_result(self.source, self.base, child, path)
                evidence = GitArchive(self.base, child, tree, git_archive._digest(path), None)
                with self.assertRaisesRegex(GitArchiveError, "direct child"):
                    verify_git_archive(self.archive, evidence)
                with self.assertRaisesRegex(GitArchiveError, "direct child"):
                    retain_git_bundle(
                        owner,
                        "forged",
                        path,
                        evidence,
                        base_sha=self.base,
                        accepted_sha=None,
                        scope=(),
                    )
                path.unlink()
        (self.source / "foreign").write_text("foreign in final delta")
        evidence = git_archive._write_bundle(self.source, self.base, None, path, scope=("foreign",))
        with self.assertRaisesRegex(GitArchiveError, "authorized output scope"):
            retain_git_bundle(
                owner,
                "forged",
                path,
                evidence,
                base_sha=self.base,
                accepted_sha=None,
                scope=("foreign",),
                excluded=frozenset({"foreign"}),
            )
        self.assertEqual(git(owner, "for-each-ref", "refs/factory"), "")
        absent = subprocess.run(
            ["git", "-C", str(owner), "cat-file", "-e", evidence.result_sha],
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(absent.returncode, 0)

    def test_uploaded_docker_worker_enforces_authorized_delta_before_transfer(self) -> None:
        self._assert_uploaded_worker("docker")

    def test_uploaded_opensandbox_worker_enforces_authorized_delta_before_transfer(self) -> None:
        self._assert_uploaded_worker("sandbox")

    def _assert_uploaded_worker(self, transport: str) -> None:
        owner = self._owner()
        scope = self._dirty_outputs()
        excluded = frozenset({"excluded"})
        resource = Mock(spec=SandboxResource)
        docker = Container(
            "run-123456abcdef", "a" * 64, "sha256:" + "b" * 64, True, "running", None, False
        )
        adapter = Mock()
        local = self.home / transport
        local.mkdir()
        sent = local / "remote"
        sent.mkdir()
        bundle = local / BUNDLE_NAME
        remote = (
            "/tmp/overfactory-git.A12345bcde"
            if transport == "docker"
            else "/factory-run/overfactory-git.A12345bcde"
        )

        def call(resource: object, argv: tuple[str, ...], **options: object) -> str:
            if argv[0] == "mktemp":
                return remote
            if argv[0] == "sh":
                return ""
            expected = _capture_arguments(
                self.base, None, f"{remote}/{BUNDLE_NAME}", scope, excluded
            )
            self.assertEqual(argv[3:], expected)
            launched = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(sent / "capture.pyz"),
                    *argv[3:-2],
                    str(sent / BUNDLE_NAME),
                    argv[-1],
                ],
                cwd=self.source,
                capture_output=True,
                text=True,
                check=True,
            )
            reply = GitArchive(**json.loads(launched.stdout))
            self._assert_recovery_tree(self.source, reply.result_sha)
            return launched.stdout

        adapter.call.side_effect = call
        adapter.upload.side_effect = lambda _, src, dest: shutil.copyfile(
            src, sent / Path(dest).name
        )
        adapter.download.side_effect = lambda _, src, dest: shutil.copyfile(
            sent / Path(src).name, dest
        )
        evidence = (
            _capture_docker(
                (adapter, docker), self.base, None, bundle, scope=scope, excluded=excluded
            )
            if transport == "docker"
            else _capture_sandbox(
                (adapter, resource), self.base, None, bundle, scope=scope, excluded=excluded
            )
        )
        retained = retain_git_bundle(
            owner,
            transport,
            bundle,
            evidence,
            base_sha=self.base,
            accepted_sha=None,
            scope=scope,
            excluded=excluded,
        )
        bundle.unlink()
        (sent / BUNDLE_NAME).unlink()
        self._assert_recovery_tree(owner, retained.result_sha)
        self.assertEqual(
            verify_retained_git(owner, transport, retained, scope=scope, excluded=excluded),
            retained,
        )

    def test_installed_detached_receiver_checks_sealed_output_before_export(self) -> None:
        directory = self.home.resolve() / "control"
        directory.mkdir(mode=0o700)
        self.archive.mkdir(mode=0o700)
        target = self.archive.resolve() / BUNDLE_NAME
        runtime = self.home.resolve() / "runtime"
        installation = installation_at(runtime)
        marker = runtime / "payload.sha256"
        digest = "e" * 64
        marker.write_text(digest)
        scope = self._dirty_outputs()
        graph = TypeAdapter(LockedGraph).validate_python(
            {
                "agents": {},
                "tasks": {},
                "sources": {},
                "nodes": [
                    {
                        "id": "write",
                        "task": "fixture",
                        "stage": "work",
                        "agent": None,
                        "depends_on": [],
                        "owns": list(scope),
                    }
                ],
            }
        )
        intake = FrozenIntake.model_validate(
            {
                "proposal_id": "a" * 64,
                "graph": graph,
                "graph_sha256": graph_identity(graph),
                "policy_sha256": "b" * 64,
                "source_files": {},
            }
        )
        worker = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id="run-123456abcdef"),
            resource_id="resource",
            start_attempt_id="1" * 32,
        )
        binding = Binding(
            run_id=worker.address.run_id,
            workspace=str(self.source.resolve()),
            config_path="method:factory.yaml",
            task=intake.proposal_id,
            mode="container",
            opensandbox=True,
            base_sha=self.base,
            opensandbox_runtime_sha256=digest,
            worker_scope=worker,
            intake=intake,
            terminal_authority=TerminalAuthority(
                request_sha256="c" * 64,
                accept_local_commit=False,
                excluded=("excluded",),
            ),
        )
        command = list(
            runtime_receiver_command(
                digest,
                "--detached-runtime",
                digest,
                "export-git",
                str(directory),
                self.base,
                "",
                str(target),
                installed=True,
            )
        )
        command[0] = sys.executable
        command[5] = str(installation.engine)
        # The fixture replaces Linux placement and the terminal Ledger read. Package loading,
        # receiver selection, binding read, scope verification and Git export are real.
        command[4] = command[4].replace(
            "receiver.main()",
            """
import contextlib, json, os, re
from factory.database.sqlite import isolated_run_history
from factory.isolated_runs import git_archive
receiver._detached_receiver_scope = lambda args: contextlib.nullcontext()
git_archive._SANDBOX_TEMP = re.compile(re.escape(os.environ["G_EXPORT_DIRECTORY"]))
isolated_run_history.sealed_export_state = lambda root, run_id: json.loads(os.environ["G_EXPORT_STATE"])
receiver.main()
from factory.isolated_runs import receiver_transfer
assert Path(receiver_transfer.__file__).resolve(strict=True).is_relative_to(engine)
""",
        )
        for case in (
            "unstarted",
            "unknown-start",
            "cancelled",
            "failed",
            "active",
            "missing-authority",
            "foreign-journal",
        ):
            with self.subTest(case=case):
                state = {
                    "run_id": binding.run_id,
                    "status": "active" if case == "active" else "cancelled",
                    "managed_intake_sha256": "d" * 64
                    if case == "foreign-journal"
                    else intake.graph_sha256,
                }
                if case == "failed":
                    state["isolated_failure"] = "terminal failure"
                active = (
                    binding
                    if case != "missing-authority"
                    else binding.model_copy(update={"terminal_authority": None})
                )
                atomic_json(directory / "start.json", active.model_dump(mode="json"))
                if case in {"unstarted", "unknown-start"}:
                    atomic_json(directory / "stop.json", {"reason": "owner cancelled"})
                if case == "unknown-start":
                    atomic_json(directory / "start-intent.json", {"pending": True})
                result = subprocess.run(
                    command,
                    cwd=self.source,
                    env={
                        **os.environ,
                        "PYTHONPATH": str(self.source),
                        "G_EXPORT_DIRECTORY": str(target.parent),
                        "G_EXPORT_STATE": json.dumps(
                            None if case in {"unstarted", "unknown-start"} else state
                        ),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if case in {"unstarted", "cancelled", "failed"}:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    evidence = GitArchive(**json.loads(result.stdout))
                    if case == "unstarted":
                        self.assertEqual(
                            evidence.tree_sha, git(self.source, "rev-parse", "HEAD^{tree}")
                        )
                    else:
                        self._assert_recovery_tree(self.source, evidence.result_sha)
                    verify_git_archive(self.archive, evidence)
                    target.unlink()
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(
                        {
                            "active": "sealed Runtime result",
                            "unknown-start": "never started",
                        }.get(case, "verified output scope"),
                        result.stderr,
                    )
                    self.assertFalse(target.exists())

    def test_package_shipped_public_example_at_its_exact_path(self) -> None:
        example = self._commit_example()
        head = git(self.source, "rev-parse", "HEAD")
        tree = git(self.source, "rev-parse", "HEAD^{tree}")
        bundle = self.home / "input.bundle"
        self.assertEqual(package_base(self.source, head, bundle), tree)
        self.assertEqual(
            git(self.source, "bundle", "list-heads", str(bundle)), f"{head} refs/factory/input/base"
        )

        git(self.source, "mv", str(example), ".env.example")
        git(self.source, "commit", "-m", "move example outside its public path")
        with self.assertRaisesRegex(GitArchiveError, "private file"):
            package_base(
                self.source, git(self.source, "rev-parse", "HEAD"), self.home / "bad.bundle"
            )
        self.assertFalse((self.home / "bad.bundle").exists())

    def test_reject_private_revision_before_the_shipped_example_was_restored(self) -> None:
        example = self._commit_example()
        original = example.read_bytes()
        example.write_bytes(original + b"TOKEN=fixture-only\n")
        git(self.source, "commit", "-am", "record populated example")
        example.write_bytes(original)
        git(self.source, "commit", "-am", "restore shipped example")
        bundle = self.home / "input.bundle"
        with self.assertRaisesRegex(GitArchiveError, "private file"):
            package_base(self.source, git(self.source, "rev-parse", "HEAD"), bundle)
        self.assertFalse(bundle.exists())

    def test_audit_package_ancestry_even_if_source_marks_its_tip_shallow(self) -> None:
        (self.source / ".env").write_text("fixture only", encoding="utf-8")
        git(self.source, "add", ".env")
        git(self.source, "commit", "-m", "added")
        git(self.source, "rm", ".env")
        git(self.source, "commit", "-m", "removed")
        head = git(self.source, "rev-parse", "HEAD")
        (self.source / ".git" / "shallow").write_text(f"{head}\n", encoding="utf-8")
        self.assertEqual(git(self.source, "rev-list", "--count", head), "1")
        bundle = self.home / "input.bundle"
        with self.assertRaisesRegex(GitArchiveError, "private file"):
            package_base(self.source, head, bundle)
        self.assertFalse(bundle.exists())

    def test_restore_accepted_head_and_exact_tree_after_worktree_moves(self) -> None:
        (self.source / "removed").unlink()
        (self.source / "retained").write_text("accepted", encoding="utf-8")
        git(self.source, "add", "-A")
        git(self.source, "commit", "-m", "accepted")
        accepted = git(self.source, "rev-parse", "HEAD")
        tree = git(self.source, "rev-parse", "HEAD^{tree}")
        git(self.source, "checkout", "--detach", self.base)
        self.assertTrue((self.source / "removed").exists())

        receipt = capture_git(self.source, "one", self.base, accepted, self.archive)
        self.assertEqual(receipt.tree_sha, tree)
        self.assertEqual(
            capture_git(self.source, "one", self.base, accepted, self.archive), receipt
        )
        git(self.source, "init", "--bare", str(self.home / "blank.git"))
        restored = self.home / "blank.git"
        self.assertEqual(restore_git_archive(restored, "one", self.archive, receipt), accepted)
        self.assertEqual(restore_git_archive(restored, "one", self.archive, receipt), accepted)
        self.assertEqual(git(restored, "ls-tree", "--name-only", accepted), ".gitignore\nretained")
        self.assertEqual(git(restored, "rev-parse", f"{accepted}^{{tree}}"), tree)
        self.assertEqual(git(restored, "for-each-ref", "refs/heads"), "")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(GitArchiveError, "tree disagrees"):
            verify_git_archive(self.archive, replace(receipt, tree_sha=self.base))
        with (self.archive / BUNDLE_NAME).open("ab") as bundle:
            bundle.write(b"tampering")
        with self.assertRaisesRegex(GitArchiveError, "hash disagrees"):
            verify_git_archive(self.archive, receipt)

    def test_cancelled_capture_preserves_dirty_state_and_excludes_credentials(self) -> None:
        (self.source / "removed").unlink()
        (self.source / "retained").write_text("edited", encoding="utf-8")
        git(self.source, "add", "retained")
        (self.source / "untracked").write_text("work to recover", encoding="utf-8")
        (self.source / "ignored").write_text("excluded", encoding="utf-8")
        (self.source / ".gitignore").write_text("ignored\ntracked-ignored\n", encoding="utf-8")
        (self.source / "tracked-ignored").write_text("staged work", encoding="utf-8")
        git(self.source, "add", "--force", "tracked-ignored")
        (self.source / ".env").write_text("fixture only", encoding="utf-8")
        (self.source / ".codex").mkdir()
        (self.source / ".codex" / "auth.json").write_text("fixture only", encoding="utf-8")
        initial = git(self.source, "status", "--short")
        receipt = capture_git(
            self.source,
            "cancel",
            self.base,
            None,
            self.archive,
            scope=(
                ".gitignore",
                ".env",
                ".codex/auth.json",
                "removed",
                "retained",
                "tracked-ignored",
                "untracked",
            ),
        )
        self.assertIsNone(receipt.accepted_sha)
        self.assertEqual(git(self.source, "status", "--short"), initial)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertEqual(
            git(self.source, "ls-tree", "--name-only", receipt.result_sha),
            ".gitignore\nretained\ntracked-ignored\nuntracked",
        )
        self.assertEqual(
            git(self.source, "show", f"{receipt.result_sha}:untracked"), "work to recover"
        )
        with self.assertRaisesRegex(GitArchiveError, "no accepted commit"):
            restore_git_archive(self.source, "cancel", self.archive, receipt)

    def test_shared_cancelled_bundle_retains_only_scoped_dirty_paths(self) -> None:
        (self.source / "retained").write_text("scoped edit")
        (self.source / "removed").unlink()
        (self.source / "foreign").write_text("another task's edit")
        result = capture_git(
            self.source, "cancel", self.base, None, self.archive, scope=("retained",)
        )
        verify_git_archive(self.archive, result)
        self.assertEqual(git(self.source, "show", f"{result.result_sha}:retained"), "scoped edit")
        self.assertEqual(git(self.source, "show", f"{result.result_sha}:removed"), "base")
        self.assertNotIn("foreign", git(self.source, "ls-tree", "--name-only", result.result_sha))
        self.assertTrue((self.source / "foreign").is_file())

    def test_reject_credential_from_intermediate_accepted_commit(self) -> None:
        (self.source / ".env").write_text("fixture only", encoding="utf-8")
        git(self.source, "add", ".env")
        git(self.source, "commit", "-m", "added")
        git(self.source, "rm", ".env")
        git(self.source, "commit", "-m", "removed")
        accepted = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(GitArchiveError, "credential path"):
            capture_git(self.source, "secret", self.base, accepted, self.archive)
        self.assertFalse((self.archive / BUNDLE_NAME).exists())

    def test_deliver_branch_preserves_checkout_and_conflict(self) -> None:
        self.assertEqual(deliver_branch(self.source, self.base, "result"), "result")
        self.assertEqual(deliver_branch(self.source, self.base, "result"), "result")
        (self.source / "retained").write_text("newer", encoding="utf-8")
        git(self.source, "add", "retained")
        git(self.source, "commit", "-m", "newer")
        tip = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DeliveryError, "different commit"):
            deliver_branch(self.source, tip, "result")
        self.assertEqual(git(self.source, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.source, "rev-parse", "result"), self.base)
