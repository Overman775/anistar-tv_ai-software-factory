"""Exercise the installed owner commands against an accepted synthetic Git result."""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import signal
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite import isolated_run_history
from factory.database.sqlite.adapter import (
    ArtifactPlacement,
    artifact_file,
    use_project_store,
    workflow_database_path,
)
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import settings, use_environment
from factory.isolated_runs import apply_result, history, publication, worktree, worktree_input
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import (
    ApplyImage,
    ApplyIntent,
    Base,
    BranchDelivery,
    CollectionGrant,
    CollectRequest,
    PullRequestDelivery,
    Request,
    Result,
    Run,
)
from factory.isolated_runs.delivery import (
    DeliveryError,
    RemoteDestination,
    deliver_branch,
    remote_destination,
)
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.host import Host
from factory.isolated_runs.project import prepare_bound_storage
from factory.locations import ProjectLocations, attach_project, resolve_project
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import use_project_locations
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_config import METHOD_CONFIG
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.runtime.scheduling.test_copy_exclusion import _admit, _read
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import make_installation

pytestmark = [
    pytest.mark.level("integration"),
    pytest.mark.skipif(os.name != "posix", reason="private Git Worktree requires POSIX"),
]

RUN = "run-000000000001"
REF = f"refs/factory/runs/{RUN}/accepted"
TEXT = ["start", *[f"base {i}" for i in range(15)], "end"]
BLOCK = ["a", "b", "c", "old", "d", "e", "f"]
REPEATED = ["start", "Block ONE", *BLOCK, "Block TWO", *BLOCK, "end"]


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        stderr=subprocess.PIPE,
    )


def sha(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", ref).decode().strip()


def lines(root: Path, text: list[str]) -> None:
    (root / "one.txt").write_text("\n".join(text) + "\n")


@dataclass
class Fixture:
    shell: LocalShell
    root: Path
    locations: ProjectLocations
    accepted: str
    intake: Intake

    def cli(self, *args: str, code: int = 0) -> Any:
        reply = subprocess.run(
            [str(self.shell.launcher), "runs", "--workspace", str(self.root), *args, "--json"],
            cwd=self.root,
            env=self.shell.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
        )
        assert reply.returncode == code, (reply.stdout, reply.stderr)
        return json.loads(reply.stdout)

    def preview(self) -> str:
        view = self.cli("result", RUN)["result"]
        assert view["result_ref"] == REF
        assert "apply" in view["choices"], view
        assert view["paths"] and "diff --git" in view["diff"]
        return str(view["preview_sha256"])

    def apply(self, preview: str, *, key: str = "return-once", code: int = 0) -> Any:
        return self.cli("apply", RUN, "--key", key, "--preview", preview, code=code)

    def owner_git(self) -> tuple[bytes, ...]:
        return (
            git(self.root, "symbolic-ref", "HEAD"),
            git(self.root, "rev-parse", "HEAD"),
            (self.root / ".git/index").read_bytes(),
            git(self.root, "diff", "--cached", "--binary"),
            git(self.root, "for-each-ref", "refs/heads/"),
            git(self.root, "rev-parse", REF),
        )


def accept_fixture(root: Path, candidate: Path, run: Run, locations: ProjectLocations) -> None:
    registry = Registry(root)
    assert run.result is not None and run.profile_id is not None
    with ExitStack() as stack:
        fixture = WorkflowFixture(stack.callback)
        fixture.fixture_policy = f"id: {run.profile_id}\n"
        fixture.register_checks(*fixture.verification_commands)
        (fixture.root / "lib/example.dart").unlink()
        git(fixture.root, "init", "-q")
        git(fixture.root, "fetch", "--no-tags", str(candidate), "HEAD")
        git(fixture.root, "switch", "-C", "main", "FETCH_HEAD")
        (fixture.root / ".git/info/exclude").write_text(
            "/.factory/\n/AGENTS.md\n/fixture-project.yaml\n/control/\n"
        )
        control = fixture.root / "control"
        atomic_json(
            control / "start.json",
            Binding(
                run_id=RUN,
                workspace=str(fixture.root),
                config_path=fixture.config["_path"],
                task="fixture",
                mode="worktree",
                source_branch=run.source_branch,
            ).model_dump(mode="json"),
        )
        with (
            use_environment({**settings(), CONTROL: str(control)}),
            patch("factory.runtime.workflow.request_worker"),
        ):
            fixture.init()
            fixture.complete()
            lifecycle_graph.archive(
                fixture.ledger,
                "completed",
                run.result.reason,
                None,
                accepted_sha=run.result.accepted_sha,
            )
        with use_project_store(locations), use_project_locations(locations):
            owner = registry.project_id()
        assert owner is not None and run.resource_id is not None
        source = FactSource(
            address=RunAddress(factory_id=owner, run_id=run.id),
            resource_id=run.resource_id,
            start_attempt_id=run.start_attempt_id,
            generation=run.private_generation,
        )
        request = CollectRequest(
            source=source,
            profile_id=run.profile_id,
            collection=run.collection,
            purpose="closure",
            request_id="a" * 32,
            result=run.result,
        )
        journal_path = workflow_database_path(fixture.root)
        with closing(sqlite3.connect(journal_path)) as db:
            db.execute("BEGIN")
            journal = isolated_run_history.capture_closed_journal(db, fixture.root, request)
            tail = io.BytesIO()
            for entry in journal.entries:
                (body,) = db.execute(
                    "SELECT body FROM artifact_blobs WHERE sha256=?", (entry.descriptor.sha256,)
                ).fetchone()
                tail.write(body)
            tail.seek(0)
        with use_project_store(locations), use_project_locations(locations):
            control_file = artifact_file(workflow_database_path(root, control=True))
            assert control_file is not None
            placement = ArtifactPlacement(control_file, artifact_file(journal_path))
            checkpoint = registry.closed_checkpoint(source, placement)
            receipt = history.accept_result(
                root, run, history.ClosureInput(journal, checkpoint, tail), None, candidate
            )
            assert history.ready_result(root, run.id, result_id=receipt.result_id) == receipt
            registry.finalize(run.id)


def create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    extras: bool = False,
    private: bool = True,
    repeated: bool = False,
    combined_check: bool = False,
) -> Fixture:
    shell = LocalShell(tmp_path / "installation", tmp_path)
    monkeypatch.setenv("PATH", shell.env["PATH"])
    intake = Intake(shell.home, tmp_path)
    root = intake.root
    initial = REPEATED if repeated else TEXT
    lines(root, initial)
    (root / "two.txt").write_text("old\n")
    (root / ".gitignore").write_text(".env\n")
    if combined_check:
        (root / "owner-policy").write_text("allow any result\n")
        with intake.gates.open("a") as stream:
            stream.write("""
      - id: combined-policy
        kind: static
        level: slice
        method: Run the approved combined policy check.
        execution:
          argv: [sh, -c, '! grep -Fxq "disallow $(cat two.txt)" owner-policy']
          cwd: .
          timeout_seconds: 10
      - id: missing-selection
        kind: tests
        level: slice
        method: Demand selection and completion evidence.
        execution: {argv: ["true"], cwd: ., timeout_seconds: 10, mode: filtered, selection_files: true}
      - id: no-full-proof
        kind: tests
        level: slice
        method: Reject a zero exit without full suite completion.
        execution: {argv: ["true"], cwd: ., timeout_seconds: 10}
      - id: combined-good
        kind: static
        level: slice
        method: Verify the accepted second file exists in the combined snapshot.
        execution:
          argv: [sh, -c, 'test "$(cat two.txt)" = "accepted second" && test "$(cat "folder/new file")" = new']
          cwd: .
          timeout_seconds: 10
""")
    if extras:
        (root / "delete.txt").write_text("delete me\n")
        (root / "rename.txt").write_text("rename me\n")
        (root / "binary").write_bytes(b"\x00before\xff\x00")
        (root / "executable").write_text("run me\n")
        (root / "executable").chmod(0o644)
        (root / "private-executable").write_text("run me privately\n")
        (root / "private-executable").chmod(0o600)
    intake.commit()
    intake.approve()
    locations = resolve_project(shell.home, root)
    assert locations is not None
    original = sha(root, "HEAD")
    request = Request(key="registered", mode="worktree", task="fixture", accept_local_commit=True)
    folder = tmp_path / "candidate"
    captured = None
    start = original
    if private:
        # Stage A, then leave B in the same file. The private start must contain B.
        lines(root, ["staged A", *initial[1:]])
        git(root, "add", "--", "one.txt")
        lines(root, ["working B", *initial[1:]])
        snapshot = worktree_input.preview(root)
        captured = worktree_input.capture(root, snapshot, key=RUN)
        start = captured.commit
        worktree_input.create_detached(root, captured, folder)
        request = request.model_copy(update={"snapshot": snapshot.sha256})
        assert git(folder, "show", "HEAD:one.txt").startswith(b"working B\n")
    else:
        git(root, "worktree", "add", "--detach", str(folder), start)
    candidate = (folder / "one.txt").read_text().splitlines()
    candidate[5 if repeated else -1] = "accepted"
    lines(folder, candidate)
    (folder / "two.txt").write_text("accepted second\n")
    if extras:
        (folder / "delete.txt").unlink()
        (folder / "rename.txt").rename(folder / "renamed with spaces.txt")
        (folder / "binary").write_bytes(b"\x00after\xf0\x00")
        (folder / "executable").chmod(0o755)
        (folder / "private-executable").chmod(0o700)
        (folder / "folder").mkdir()
        (folder / "folder/new file").write_bytes(b"new\n")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "Synthetic accepted contribution")
    accepted = sha(folder, "HEAD")
    result = Result(outcome="completed", accepted_sha=accepted, reason="Synthetic acceptance")
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    run = Run(
        id=RUN,
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode()),
        config_path=METHOD_CONFIG,
        mode="worktree",
        profile_id="intake",
        collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
        source_branch="main",
        original_head=original,
        base=Base(commit=start, branch=None if private else "main"),
        private_input=captured,
        private_generation="c" * 64 if private else None,
        stage="archive",
        created_at=1,
        prepared_at=2,
        reserved=True,
        resource_id=str(folder),
        result=result,
    )
    with use_project_store(locations), use_project_locations(locations):
        prepare_bound_storage(root, provision=True)
        Registry(root).submit(run.request, run.config_path, lambda: run)
    accept_fixture(root, folder, run, locations)
    git(root, "worktree", "remove", str(folder))
    assert not (locations.control_state / "memory" / RUN / "archive").exists()

    # Record any attempt to travel through the private run's external delivery boundary.
    for executable in ("gh", "ssh"):
        script = shell.bin / executable
        script.write_text('#!/bin/sh\ntouch "$HOME/external-called"\nexit 23\n')
        script.chmod(0o700)
    git(root, "remote", "add", "origin", "git@example.invalid:synthetic/owner.git")
    return Fixture(shell, root, locations, accepted, intake)


def test_owner_conflict_stale_preview_and_exact_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(tmp_path, monkeypatch, extras=True)
    root = run.root
    original_git = run.owner_git()
    delta = run.preview()
    lines(root, ["working B", *TEXT[1:-1], "owner overlapping"])
    one, two = root / "one.txt", root / "two.txt"
    overlap = one.read_bytes()
    assert "conflicts" in run.cli("result", RUN)["result"]["message"]
    assert not run.apply(delta, code=1)["ok"]
    assert (one.read_bytes(), two.read_bytes()) == (overlap, b"old\n")
    assert not (root / "folder").exists()
    assert run.owner_git() == original_git

    lines(root, ["working B and later owner change", *TEXT[1:]])
    (root / ".env").write_text("untouched synthetic ignored marker\n")
    with_new_preview = run.preview()
    assert delta != with_new_preview
    assert "Stale result preview" in run.apply(delta, code=1)["error"]["message"]
    (root / "FoLdEr").mkdir()
    assert "alias" in run.cli("result", RUN)["result"]["message"]
    assert not run.apply(with_new_preview, code=1)["ok"]
    assert two.read_bytes() == b"old\n"
    (root / "FoLdEr").rmdir()
    (root / "folder").mkdir()
    collision = root / "folder/new file"
    collision.write_text("owner collision\n")
    assert not run.apply(with_new_preview, code=1)["ok"]
    assert collision.read_text() == "owner collision\n"
    assert two.read_bytes() == b"old\n"
    collision.unlink()
    applied = run.apply(with_new_preview)["result"]
    assert applied["state"] == "applied"
    assert applied["combined_checks"] == "required"
    assert one.read_text().splitlines() == [
        "working B and later owner change",
        *TEXT[1:-1],
        "accepted",
    ]
    assert two.read_bytes() == b"accepted second\n"
    assert (root / "binary").read_bytes() == b"\x00after\xf0\x00"
    assert stat.S_IMODE((root / "executable").stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "private-executable").stat().st_mode) == 0o700
    assert not (root / "delete.txt").exists()
    assert not (root / "rename.txt").exists()
    assert (root / "renamed with spaces.txt").read_bytes() == b"rename me\n"
    assert collision.read_bytes() == b"new\n"
    assert (root / ".env").read_bytes() == b"untouched synthetic ignored marker\n"
    assert run.owner_git() == original_git
    version = (one.stat().st_ino, one.stat().st_mtime_ns)
    assert run.apply(with_new_preview)["result"] == applied
    assert (one.stat().st_ino, one.stat().st_mtime_ns) == version
    assert not run.apply(with_new_preview, key="new-key", code=1)["ok"]
    assert run.cli("result", RUN)["result"]["choices"] == ["keep"]
    assert run.cli("status", RUN)["result"]["result"]["accepted_sha"] == run.accepted
    assert (
        "cannot be published" in run.cli("branch", RUN, "test/private", code=1)["error"]["message"]
    )
    assert not (tmp_path / "external-called").exists()
    assert run.owner_git() == original_git


@pytest.mark.parametrize("phase", ["before", "partial", "after", "confirmed"])
def test_killed_apply_replays_by_physical_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    run = create(tmp_path, monkeypatch)
    root = run.root
    before_git = run.owner_git()
    before_one = (root / "one.txt").read_bytes()
    preview = run.preview()
    # Execute the installed owner CLI in another process. Interrupt after actual
    # checkpoints or owner writes, using a test-only wrapper around the real effect.
    injection = """
import os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
home = Path(sys.argv.pop(1))
phase = sys.argv.pop(1)
from factory.cli import main
from factory.database.sqlite.isolated_run_registry import Registry
checkpoint = Registry.checkpoint_owner_apply
replace = os.replace
def kill():
    os.kill(os.getpid(), signal.SIGKILL)
def checkpoint_fault(self, run_id, expected, intent):
    if phase == 'after' and intent is not None and intent.confirmed:
        kill()
    result = checkpoint(self, run_id, expected, intent)
    if intent is not None and ((phase == 'confirmed' and intent.confirmed) or
                               (phase == 'before' and intent.started)):
        kill()
    return result
def replace_fault(source, target, *args, **kwargs):
    result = replace(source, target, *args, **kwargs)
    if phase == 'partial' and target == 'one.txt' and kwargs.get('dst_dir_fd') is not None:
        kill()
    return result
Registry.checkpoint_owner_apply = checkpoint_fault
os.replace = replace_fault
sys.exit(main(installation_home=home))
"""
    process = subprocess.run(
        [
            str(run.shell.python),
            "-I",
            "-B",
            "-c",
            injection,
            str(run.shell.home.engine),
            str(run.shell.home.home.directory),
            phase,
            "runs",
            "--workspace",
            str(root),
            "apply",
            RUN,
            "--key",
            "return-once",
            "--preview",
            preview,
            "--json",
        ],
        cwd=root,
        env=run.shell.env,
        capture_output=True,
        timeout=25,
        check=False,
    )
    assert process.returncode == -signal.SIGKILL, (process.stdout, process.stderr)
    marker = root / ".git/factory-copy-owner"
    assert marker.is_file()
    assert run.owner_git() == before_git
    one, two = root / "one.txt", root / "two.txt"
    assert one.read_bytes() == (
        before_one if phase == "before" else before_one.replace(b"end\n", b"accepted\n")
    )
    assert two.read_bytes() == (
        b"old\n" if phase in {"before", "partial"} else b"accepted second\n"
    )
    version = one.stat().st_ino

    if phase == "partial":
        receipt = run.apply(preview, code=1)["result"]
        assert receipt["state"] == "reconcile" and receipt["paths"] == ["two.txt"]
        assert run.cli("status", RUN)["result"]["next_action"] == "reconcile_apply"
        assert one.stat().st_ino == version and two.read_bytes() == b"old\n"
        assert marker.is_file()
        # The owner reproduces the remaining postimage manually; replay only confirms it.
        two.write_bytes(b"accepted second\n")
    assert run.apply(preview)["result"]["state"] == "applied"
    if phase != "before":
        assert one.stat().st_ino == version
    assert two.read_bytes() == b"accepted second\n"
    assert not marker.exists()
    assert run.owner_git() == before_git


def test_second_installation_reservation_blocks_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(tmp_path, monkeypatch, private=False)
    root = run.root
    auth = run.preview()
    other = attach_project(make_installation(tmp_path / "other"), root)
    queued_id = run.intake.submit(run.intake.propose()["id"], key="shared-writer")["id"]
    with use_project_store(run.locations), use_project_locations(run.locations):
        queued = Registry(root).get(queued_id)
    assert queued.mode == "shared"
    with use_project_store(other), use_project_locations(other):
        Registry(root).submit(queued.request, queued.config_path, lambda: queued)
    head = run.owner_git()
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_admit, args=(other, queued_id, child, tmp_path / "started", True))
    try:
        process.start()
        child.close()
        assert _read(parent) == "ready"
        parent.send("admit")
        assert _read(parent) is True
        assert process.is_alive()
        assert "is in use" in run.apply(auth, code=1)["error"]["message"]
        assert (root / "two.txt").read_bytes() == b"old\n"
        assert (root / "one.txt").read_text().splitlines()[-1] == "end"
        process.kill()
        process.join(10)
        assert process.exitcode == -signal.SIGKILL
        assert "is in use" in run.apply(auth, code=1)["error"]["message"]
        assert (root / "two.txt").read_bytes() == b"old\n"
        assert (root / "one.txt").read_text().splitlines()[-1] == "end"
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        parent.close()
        child.close()
    assert run.owner_git() == head
    with use_project_store(other), use_project_locations(other):
        uncertain = Registry(root).get(queued_id)
        assert uncertain.copy_grant is not None
        [admission] = uncertain.worker_admissions.values()
        assert admission.evidence is not None and admission.evidence.status == "unknown"
        uncertain.copy_grant.verify()


def test_clean_result_keeps_explicit_branch_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(tmp_path, monkeypatch, private=False)
    head = run.owner_git()
    assert run.cli("result", RUN)["result"]["choices"] == ["keep", "branch", "apply"]
    assert run.owner_git() == head
    assert run.cli("branch", RUN, "accepted/explicit")["result"]["accepted_sha"] == run.accepted
    assert sha(run.root, "refs/heads/accepted/explicit") == run.accepted
    assert (run.root / "two.txt").read_bytes() == b"old\n"


def test_publication_reconciles_only_the_original_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = create(tmp_path, monkeypatch, private=False)
    root = fixture.root
    branch = BranchDelivery(branch="lost-branch")
    pr = PullRequestDelivery(base="main")
    local_remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(local_remote))
    git(root, "push", str(local_remote), "refs/heads/main")
    original_url = "git@example.invalid:synthetic/owner.git"
    remote_ref = f"refs/heads/factory/isolated/{RUN}"

    def destination(root: Path, name: str) -> RemoteDestination:
        # Keep production recipient validation. Replace only the push transport path.
        return replace(remote_destination(root, name), url=str(local_remote))

    def lost_branch(*args: Any, **opts: Any) -> None:
        deliver_branch(*args, **opts)
        raise OSError("lost local acknowledgement")

    missing = subprocess.CompletedProcess([], 0, "[]", "")
    lost = subprocess.CompletedProcess([], 1, "", "lost remote acknowledgement")
    url = "https://example.invalid/synthetic/owner/pull/42"
    found = subprocess.CompletedProcess(
        [],
        0,
        json.dumps(
            [
                {
                    "url": url,
                    "baseRefName": "main",
                    "headRefName": f"factory/isolated/{RUN}",
                    "headRefOid": fixture.accepted,
                    "isCrossRepository": False,
                }
            ]
        ),
        "",
    )

    def change_recipient(*_args: object) -> subprocess.CompletedProcess[str]:
        git(root, "remote", "set-url", "origin", "git@example.invalid:different/owner.git")
        return missing

    with use_project_store(fixture.locations), use_project_locations(fixture.locations):
        with patch.object(publication, "deliver_branch", side_effect=lost_branch):
            with pytest.raises(OSError, match="lost local acknowledgement"):
                publication.publish_result(root, RUN, branch)
        assert publication.publish_result(root, RUN, branch) == {
            "run_id": RUN,
            "accepted_sha": fixture.accepted,
            "delivery": branch.branch,
        }
        git(root, "update-ref", "-d", "refs/heads/lost-branch")
        with pytest.raises(DeliveryError, match="Cannot prove the previous delivery"):
            publication.publish_result(root, RUN, branch)

        with patch.object(publication, "remote_destination", side_effect=destination):
            with patch("factory.isolated_runs.delivery._gh", side_effect=change_recipient):
                with pytest.raises(Invalid, match="GitHub destination changed"):
                    publication.publish_result(root, RUN, pr)
            assert not git(local_remote, "for-each-ref", remote_ref)
            git(root, "remote", "set-url", "origin", original_url)
            with patch(
                "factory.isolated_runs.delivery._gh",
                side_effect=[missing, lost, missing, missing, found],
            ) as boundary:
                with pytest.raises(DeliveryError, match="lost remote acknowledgement"):
                    publication.publish_result(root, RUN, pr)
                with pytest.raises(Invalid, match="Reconcile the original GitHub pull request"):
                    publication.publish_result(root, RUN, PullRequestDelivery(base="changed"))
                with pytest.raises(DeliveryError, match="Cannot prove the previous"):
                    publication.publish_result(root, RUN, pr)
                assert publication.publish_result(root, RUN, pr) == {
                    "run_id": RUN,
                    "accepted_sha": fixture.accepted,
                    "delivery": url,
                }
            assert [call.args[1] for call in boundary.call_args_list] == [
                "list",
                "create",
                "list",
                "list",
                "list",
            ]
        assert sha(local_remote, remote_ref) == fixture.accepted


def test_public_child_uses_retained_parent_and_rejects_a_shifted_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = create(tmp_path, monkeypatch, private=False)
    root = fixture.root
    with use_project_store(fixture.locations), use_project_locations(fixture.locations):
        registry = Registry(root)
        parent = registry.get(RUN)
        request = Request(key="dependent", mode="worktree", task="next", predecessor=RUN)
        queued = Run(
            id="run-000000000002",
            request=request,
            predecessor=RUN,
            mode="worktree",
            definition=parent.definition,
            definition_sha256=parent.definition_sha256,
            profile_id=parent.profile_id,
            collection=parent.collection,
            config_path=parent.config_path,
            source_branch=parent.source_branch,
            stage="queued",
            created_at=3,
        )

        def verify_predecessor(candidate: Run) -> None:
            assert candidate.predecessor == parent.id
            assert candidate.predecessor_result_id == parent.result_id
            receipt = history.ready_result(
                root, parent.id, result_id=candidate.predecessor_result_id
            )
            assert receipt is not None and receipt.private_start is None
            assert (
                candidate.base is not None and receipt.result.accepted_sha == candidate.base.commit
            )
            registry.require_public_base(candidate.base.commit)

        registry.submit(request, parent.config_path, lambda: queued)
        unrelated_request = Request(key="unrelated", mode="worktree", task="fixture")
        original = sha(root, "HEAD")
        unrelated = queued.model_copy(
            update={
                "id": "run-000000000003",
                "request": unrelated_request,
                "predecessor": None,
                "base": Base(commit=original, branch="main"),
            }
        )
        registry.submit(unrelated_request, parent.config_path, lambda: unrelated)
        for when in ("own-limit", "later-limit", "after-verifier"):

            def limit(candidate: Run, case: str = when) -> int:
                if (case, candidate.id) in (
                    ("own-limit", queued.id),
                    ("later-limit", unrelated.id),
                ):
                    git(root, "update-ref", REF, original, fixture.accepted)
                if candidate.id == unrelated.id:
                    raise Invalid("Fixture only tests the dependent reservation")
                return 1

            def verify(candidate: Run, case: str = when) -> None:
                verify_predecessor(candidate)
                if case == "after-verifier":
                    git(root, "update-ref", REF, original, fixture.accepted)

            registry.admit(limit, verify_predecessor=verify)
            blocked = registry.get(queued.id)
            assert not blocked.reserved and blocked.base is None
            assert blocked.predecessor_result_id is None
            assert "Git retention ref" in (blocked.reason or "")
            git(root, "update-ref", REF, fixture.accepted, original)
        registry.admit(lambda _run: 1, verify_predecessor=verify_predecessor)
        child = registry.get(queued.id)
        assert child.reserved and child.predecessor_result_id == parent.result_id
        assert child.base == Base(commit=fixture.accepted, branch="main")
        environment = Environment(root, child)
        with pytest.raises(Invalid, match="Predecessor custody was not verified"):
            environment.create()
        git(root, "update-ref", REF, original, fixture.accepted)
        with pytest.raises(ValueError, match="Git retention ref"):
            environment.create(verify_predecessor=verify_predecessor)
        assert not worktree.location(root, child).exists()
        git(root, "update-ref", REF, fixture.accepted, original)
        checkout = environment.create(verify_predecessor=verify_predecessor)
        assert isinstance(checkout, Path)
        assert sha(checkout, "HEAD^{tree}") == sha(root, f"{fixture.accepted}^{{tree}}")
        assert (checkout / "two.txt").read_text() == "accepted second\n"


def test_host_reopens_the_retained_predecessor_at_admission_and_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = create(tmp_path, monkeypatch, private=False)
    root = fixture.root
    request = Request(key="host-dependent", mode="worktree", task="next", predecessor=RUN)
    with use_project_store(fixture.locations), use_project_locations(fixture.locations):
        host = Host(root)
        parent = host.registry.get(RUN)
        assert parent.result_id is not None
        queued = Run(
            id="run-000000000002",
            request=request,
            predecessor=RUN,
            mode="worktree",
            definition=parent.definition,
            definition_sha256=parent.definition_sha256,
            profile_id=parent.profile_id,
            collection=parent.collection,
            config_path=parent.config_path,
            source_branch=parent.source_branch,
            stage="queued",
            created_at=3,
        )
        host.registry.submit(request, queued.config_path, lambda: queued)
        original = sha(root, "HEAD")
        with (
            ThreadPoolExecutor(max_workers=1) as unused_pool,
            patch.object(host, "_ready_teacher", return_value=None),
            patch.object(host, "_run_limit", return_value=1),
        ):
            git(root, "update-ref", REF, original, fixture.accepted)
            host._service_admission(unused_pool, unused_pool, {})
            blocked = host.registry.get(queued.id)
            assert not blocked.reserved and "Git retention ref" in (blocked.reason or "")
            assert not worktree.location(root, queued).exists()
            git(root, "update-ref", REF, fixture.accepted, original)
            host._service_admission(unused_pool, unused_pool, {})
        admitted = host.registry.get(queued.id)
        assert admitted.reserved and admitted.predecessor_result_id == parent.result_id
        assert admitted.base == Base(commit=fixture.accepted, branch="main")
        _, checkout = host.create_local(admitted, Environment(root, admitted))
        assert isinstance(checkout, Path)
        assert sha(checkout, "HEAD^{tree}") == sha(root, f"{fixture.accepted}^{{tree}}")


def test_repeated_context_never_moves_the_change_to_the_other_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(tmp_path, monkeypatch, repeated=True)
    root = run.root
    original_git = run.owner_git()
    authorization = run.preview()
    two = root / "two.txt"
    for overlap in ("owner overlap", "accepted"):
        owner = ["working B", *REPEATED[1:]]
        owner[5] = overlap
        lines(root, owner)
        assert "conflicts" in run.cli("result", RUN)["result"]["message"]
        assert run.apply(authorization, code=1)["ok"] is False
        assert (root / "one.txt").read_text().splitlines() == owner
        assert two.read_bytes() == b"old\n"
        assert run.owner_git() == original_git
    owner = ["unrelated owner change", *REPEATED[1:]]
    owner[13] = "owner edit in the second block"
    lines(root, owner)
    assert run.apply(run.preview())["result"]["state"] == "applied"
    owner[5] = "accepted"
    assert (root / "one.txt").read_text().splitlines() == owner
    assert two.read_bytes() == b"accepted second\n"
    assert run.owner_git() == original_git


def test_combined_identity_covers_each_materialized_addition(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "source"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Combined snapshot fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "commit.gpgSign", "false")
    (root / "tracked").write_bytes(b"tracked")
    git(root, "add", "tracked")
    git(root, "commit", "-m", "Base")

    def read_snapshot(name: str, content: bytes, mode: int) -> worktree_input.WorktreePreview:
        path = root / name
        path.write_bytes(content)
        path.chmod(mode)
        return apply_result.combined(
            root,
            ApplyIntent(
                key="return",
                preview_sha256="a" * 64,
                result_id="b" * 64,
                source_sha256="c" * 64,
                before={name: None},
                after={name: ApplyImage(sha256=digest(content), mode=mode)},
            ),
        )

    (root / "alternate").write_bytes(b"original")
    initial = read_snapshot("added", b"original", 0o644)
    alternate = read_snapshot("alternate", b"original", 0o644)
    changed = read_snapshot("added", b"different", 0o644)
    executable = read_snapshot("added", b"original", 0o755)
    assert len({item.sha256 for item in (initial, alternate, changed, executable)}) == 4

    copy = tmp_path / "combined"
    copy.mkdir()
    assert apply_result.materialize(root, executable, copy) == {
        "tracked": digest(b"tracked"),
        "added": digest(b"original"),
    }
    assert not (copy / "alternate").exists()
    assert (copy / "added").read_bytes() == b"original"
    assert (copy / "added").stat().st_mode & 0o111 == 0o111


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the qualified Local command sandbox")
@pytest.mark.usefixtures("installed_local_capacity")
def test_apply_and_archive_have_separate_check_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(tmp_path, monkeypatch, combined_check=True, extras=True)
    untouched = run.owner_git()
    (run.root / "owner-policy").write_text("disallow accepted second\n")
    assert (
        "confirmed apply"
        in run.cli("result", RUN, "--check", "combined-policy", code=1)["error"]["message"]
    )
    receipt = run.apply(run.preview())["result"]
    assert run.cli("result", RUN)["result"]["apply_state"] == "applied"
    assert not (run.locations.control_state / "memory" / RUN / "combined-checks").exists()
    assert (
        "unknown registered check"
        in run.cli("result", RUN, "--check", "/bin/sh", code=1)["error"]["message"]
    )
    check = run.cli("result", RUN, "--check", "combined-policy", code=1)["result"]
    assert check["outcome"] == "FAIL" and check["exit_code"] == 1
    assert check["combined_sha256"] == receipt["combined_sha256"]
    assert json.loads(Path(check["receipt"]).read_bytes()) == check
    assert Path(check["stdout"]).is_file() and Path(check["stderr"]).is_file()
    passed = run.cli("result", RUN, "--check", "combined-good")["result"]
    assert passed["outcome"] == "PASS" and passed["exit_code"] == 0
    assert passed["combined_sha256"] == check["combined_sha256"]
    added = run.root / "folder/new file"
    alternate = added.with_name("another file")
    receipts = Path(passed["receipt"]).parent.parent
    before = set(receipts.iterdir())

    def assert_stale_addition() -> None:
        stale = run.cli("result", RUN, "--check", "combined-good", code=1)
        assert "Applied working files changed" in stale["error"]["message"]
        assert set(receipts.iterdir()) == before

    added.write_bytes(b"other\n")
    assert_stale_addition()
    added.write_bytes(b"new\n")
    added.chmod(0o755)
    assert_stale_addition()
    added.chmod(0o644)
    added.rename(alternate)
    assert_stale_addition()
    alternate.rename(added)
    empty = run.cli("result", RUN, "--check", "missing-selection", code=1)["result"]
    assert empty["outcome"] == "BLOCKED" and empty["exit_code"] == 0
    assert "selection/completion" in empty["diagnostic"]
    full = run.cli("result", RUN, "--check", "no-full-proof", code=1)["result"]
    assert full["outcome"] == "BLOCKED" and full["exit_code"] == 0
    assert "full test selection/completion" in full["diagnostic"]
    assert run.cli("status", RUN)["result"]["result"]["outcome"] == "completed"
    assert sha(run.root, REF) == run.accepted
    assert run.owner_git() == untouched
    assert (run.root / "owner-policy").read_text() == "disallow accepted second\n"
    (run.root / "owner-policy").write_text("allow any result\n")
    stale = run.cli("result", RUN, "--check", "combined-policy", code=1)["error"]
    assert "changed since apply" in stale["message"]
