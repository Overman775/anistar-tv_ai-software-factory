"""One accepted outcome, verified away from its owner and published without replacement."""

import errno
import json
import sqlite3
import stat
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.sqlite import artifacts, graph_documents, workflow_db
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import settings, use_environment
from factory.isolated_runs import git_archive
from factory.isolated_runs.archive_files import archive_digest
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import Base, CollectionGrant, Request, Result, Run
from factory.isolated_runs.git_archive import GitArchive, GitArchiveError, verify_portable_git
from factory.isolated_runs.history import accept_result
from factory.isolated_runs.project import git as git_output
from factory.isolated_runs.result_export import export_result, verify_export
from factory.paths import FACTORY_ROOT
from factory.processes.publication import move_new
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from tests.factory.runtime.test_project_store import attached, checkout, local_closure_fixture
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git


def rehash_member(directory: Path, name: str) -> None:
    """Preserve the logical identity to exercise checks below the file checksum."""
    manifest = directory / "manifest.json"
    data = json.loads(manifest.read_text())
    member = next(item for item in data["members"] if item["name"] == name)
    path = directory / name
    member.update(size=path.stat().st_size, sha256=archive_digest(path))
    manifest.write_text(json.dumps(data))


@pytest.mark.level("integration")
def test_export_lost_result_does_not_read_private_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locations = attached(tmp_path)
    root = locations.workspace.root.directory
    run_id = "run-123456abcdef"
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    request = Request(key=run_id, task="lost", mode="worktree")
    outcome = Result(outcome="cancelled", reason="fixture resource lost")
    run = Run(
        id=run_id,
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode()),
        config_path=str(root / ".factory/project.yaml"),
        profile_id="test",
        collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
        mode="worktree",
        stage="archive",
        reserved=True,
        created_at=0,
        lost_resource=True,
        result=outcome,
    )
    with use_project_store(locations):
        registry = Registry(root)
        registry.submit(request, run.config_path, lambda: run)
        other_request = Request(key="other", task="unrelated run", mode="worktree")
        other = run.model_copy(
            update={"id": "run-abcdef123456", "request": other_request, "reserved": False}
        )
        registry.submit(other_request, run.config_path, lambda: other)
        private_body = b"shared body held by two private prefixes"
        sha = digest(private_body)
        with workflow_db.database(root, control=True) as db:
            db.execute("INSERT INTO artifact_blobs VALUES (?,?)", (sha, private_body))
            db.executemany(
                "INSERT INTO incoming_artifacts(run_id,ordinal,path,kind,sha256) VALUES (?,0,?,'usage',?)",
                (
                    (key, f".factory/memory/history/{key}/usage.acpx.json", sha)
                    for key in (run_id, other.id)
                ),
            )
        accepted = accept_result(root, run, None, None, None)
        assert accepted.evidence.kind == "lost"
        assert accepted.evidence.proof.artifact_position == 1

        def unexpected(*_: object) -> None:
            pytest.fail("Export traversed a private artifact inventory")

        monkeypatch.setattr(artifacts, "verified_incoming", unexpected)
        target = tmp_path / "export"
        manifest = export_result(root, run_id, target)
        assert manifest.receipt == accepted
        assert [gap.kind for gap in accepted.missing] == ["journal", "git", "events"]
        assert {path.name for path in target.iterdir()} == {"manifest.json"}
        assert private_body not in (target / "manifest.json").read_bytes()
        assert other.id not in (target / "manifest.json").read_text()
        with pytest.raises(Invalid, match="destination already exists"):
            export_result(root, run_id, target)

        collision = tmp_path / "collision"

        def compete(staging: Path, destination: Path) -> None:
            destination.mkdir()
            move_new(staging, destination)

        with (
            patch("factory.isolated_runs.result_export.move_new", side_effect=compete),
            pytest.raises(Invalid, match="destination already exists"),
        ):
            export_result(root, run_id, collision)
        assert not list(collision.iterdir())
        assert not list(tmp_path.glob(".factory-run-export-*"))

        interrupted = tmp_path / "interrupted"
        with patch("factory.isolated_runs.result_export.move_new", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                export_result(root, run_id, interrupted)
        assert not interrupted.exists()
        assert not list(tmp_path.glob(".factory-run-export-*"))

        committed = tmp_path / "published-before-interruption"

        def lose_response(staging: Path, destination: Path) -> None:
            move_new(staging, destination)
            raise KeyboardInterrupt

        with patch("factory.isolated_runs.result_export.move_new", side_effect=lose_response):
            with pytest.raises(KeyboardInterrupt):
                export_result(root, run_id, committed)
        assert verify_export(committed, run_id) == manifest

    standalone = tmp_path / "offline"
    standalone.mkdir()
    monkeypatch.chdir(standalone)
    moved = target.rename(standalone / "received")
    assert verify_export(moved, run_id, result_id=accepted.result_id) == manifest
    with pytest.raises(Invalid, match="another run or result"):
        verify_export(moved, "run-000000000000")
    extra = moved / "workflow.sqlite3-wal"
    extra.touch()
    with pytest.raises(Invalid, match="directory members"):
        verify_export(moved, run_id)
    extra.unlink()
    manifest_path = moved / "manifest.json"
    original = manifest_path.read_text()
    for variant in ("reason", "gaps", "order"):
        changed = json.loads(original)
        if variant == "reason":
            changed["receipt"]["evidence"]["proof"]["reason"] = "other loss"
        elif variant == "gaps":
            changed["receipt"]["missing"].pop()
        else:
            changed["receipt"]["missing"].reverse()
        changed["result_id"] = graph_identity(["result-receipt", changed["receipt"]])
        manifest_path.write_text(json.dumps(changed))
        with pytest.raises(Invalid, match="Invalid portable manifest receipt"):
            verify_export(moved, run_id)
    manifest_path.write_text(original)
    replacement = manifest_path.rename(tmp_path / "separate-original")
    manifest_path.symlink_to(replacement)
    with pytest.raises(Invalid, match="Unsafe archive file"):
        verify_export(moved, run_id)


@pytest.mark.level("integration")
def test_portable_git_rejects_bad_history_and_extra_pack_objects(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    checkout(source)
    base = git_output(source, "rev-parse", "HEAD")
    tree = git_output(source, "rev-parse", "HEAD^{tree}")
    git(source, "commit", "--allow-empty", "-qm", "Recovery")
    head = git_output(source, "rev-parse", "HEAD")
    bundle = tmp_path / "result.bundle"
    git_archive._bundle_result(source, base, head, bundle)
    original = GitArchive(base, head, tree, archive_digest(bundle), None)
    verify_portable_git(bundle, original, base_only=True)

    header, _, _ = bundle.read_bytes().partition(b"\n\n")
    extra = subprocess.run(
        ["git", "-C", str(source), "hash-object", "-w", "--stdin"],
        input=b"unreferenced content",
        capture_output=True,
        check=True,
    ).stdout
    pack = subprocess.run(
        ["git", "-C", str(source), "pack-objects", "--revs", "--stdout"],
        input=head.encode() + b"\n" + extra,
        capture_output=True,
        check=True,
    ).stdout
    bundle.write_bytes(header + b"\n\n" + pack)
    with pytest.raises(GitArchiveError, match="unreachable objects"):
        verify_portable_git(
            bundle, replace(original, bundle_sha256=archive_digest(bundle)), base_only=True
        )

    bundle.unlink()
    git(source, "commit", "--allow-empty", "-qm", "Second snapshot")
    later = git_output(source, "rev-parse", "HEAD")
    git_archive._bundle_result(source, base, later, bundle)
    with pytest.raises(GitArchiveError, match="not the direct child"):
        verify_portable_git(
            bundle, GitArchive(base, later, tree, archive_digest(bundle), None), base_only=True
        )

    bundle.unlink()
    prohibited = source / ".factory/hosts.local.yaml"
    prohibited.parent.mkdir()
    prohibited.write_text("fixture-prohibited-path: true\n")
    git(source, "add", "-f", ".factory/hosts.local.yaml")
    git(source, "commit", "-qm", "Prohibited historical path")
    git(source, "rm", ".factory/hosts.local.yaml")
    git(source, "commit", "-qm", "Remove prohibited path from the visible tree")
    restricted_base = git_output(source, "rev-parse", "HEAD")
    git(source, "commit", "--allow-empty", "-qm", "Recovery from restricted base")
    restricted_head = git_output(source, "rev-parse", "HEAD")
    git_archive._bundle_result(source, restricted_base, restricted_head, bundle)
    with pytest.raises(GitArchiveError, match="private file in its reachable history"):
        verify_portable_git(
            bundle,
            GitArchive(restricted_base, restricted_head, tree, archive_digest(bundle), None),
            base_only=True,
        )


@pytest.mark.level("integration")
@pytest.mark.parametrize("case", ["manifest-only", "prepared", "prohibited"])
def test_export_accepted_before_start(tmp_path: Path, case: str) -> None:
    locations = attached(tmp_path)
    root = locations.workspace.root.directory
    if case == "prohibited":
        marker = root / ".factory/hosts.local.yaml"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("synthetic-provider: prohibited-history\n")
        git(root, "add", "-f", ".factory/hosts.local.yaml")
        git(root, "commit", "-qm", "Prohibited ancestry")
        git(root, "rm", ".factory/hosts.local.yaml")
        git(root, "commit", "-qm", "Remove the tracked settings")
    prepared = case != "manifest-only"
    base = git_output(root, "rev-parse", "HEAD")
    tree = git_output(root, "rev-parse", "HEAD^{tree}")
    run_id = "run-124356abcdef"
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    request = Request(key=run_id, task="cancel before start", mode="worktree")
    run = Run(
        id=run_id,
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode()),
        config_path=str(root / ".factory/project.yaml"),
        profile_id="test",
        collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
        mode="worktree",
        stage="archive",
        reserved=True,
        created_at=0,
        prepared_at=1 if prepared else None,
        base=Base(commit=base, branch="main") if prepared else None,
        result=Result(outcome="cancelled", reason="cancelled before starting"),
    )
    target = tmp_path / "portable"
    with (
        use_project_store(locations),
        patch(
            "factory.isolated_runs.history.control_config_path", return_value=Path(run.config_path)
        ),
        patch(
            "factory.isolated_runs.history.load_config",
            return_value={"_project": {"data": {"id": "test"}}},
        ),
    ):
        Registry(root).submit(request, run.config_path, lambda: run)
        accepted = accept_result(root, run, None, None, root if prepared else None)
        if case == "prohibited":
            with pytest.raises(Invalid, match="Portable Git verification failed"):
                export_result(root, run.id, target)
            assert not target.exists()
            assert not list(tmp_path.glob(".factory-run-export-*"))
            return
        manifest = export_result(root, run.id, target)

    assert verify_export(target, run.id, result_id=accepted.result_id) == manifest
    assert manifest.receipt == accepted and accepted.evidence.kind == "before_start"
    assert [(gap.kind, gap.reason) for gap in accepted.missing] == [
        ("journal", "Workflow was not started")
    ]
    assert {member.name for member in manifest.members} == (
        {"result.bundle"} if prepared else set()
    )
    assert {path.name for path in target.iterdir()} == {
        "manifest.json",
        *(m.name for m in manifest.members),
    }
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in target.iterdir())
    if prepared:
        assert accepted.git.kind == "recovery"
        assert (accepted.git.base, accepted.git.tree) == (base, tree)
        return

    manifest_path = target / "manifest.json"
    original = manifest_path.read_text()
    for key in ("proof", "missing"):
        changed = json.loads(original)
        if key == "proof":
            changed["receipt"]["evidence"]["proof"]["authority_id"] = "b" * 64
        else:
            changed["receipt"]["missing"] = []
        changed["result_id"] = graph_identity(["result-receipt", changed["receipt"]])
        manifest_path.write_text(json.dumps(changed))
        with pytest.raises(Invalid, match="Invalid portable manifest receipt"):
            verify_export(target, run.id)

    manifest_path.write_text('{"kind":"duplicate",' + original.lstrip()[1:])
    with pytest.raises(Invalid, match="Invalid portable manifest JSON"):
        verify_export(target, run.id)

    sentinel = "synthetic-private-marker"
    data = json.loads(original)
    data["receipt"]["owner"]["run_id"] = sentinel
    manifest_path.write_text(json.dumps(data))
    with pytest.raises(Invalid, match="Invalid portable manifest receipt") as parser_error:
        verify_export(target, run.id)
    assert sentinel not in json.dumps({"error": str(parser_error.value)})

    manifest_path.write_text(original)
    with patch(
        "factory.isolated_runs.result_export.ArchiveFiles.copy",
        side_effect=OSError(errno.EIO, sentinel, "/private/factory-verify-export-staging"),
    ):
        with pytest.raises(Invalid, match="Portable package files could not be read") as io_error:
            verify_export(target, run.id)
    public_error = json.dumps({"error": str(io_error.value)})
    assert sentinel not in public_error and "factory-verify-export-staging" not in public_error


@pytest.mark.level("integration")
def test_export_completed_with_the_original_teacher_seed(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    root = fixture.root
    checkout(root)
    base = git_output(root, "rev-parse", "HEAD")
    git(root, "commit", "--allow-empty", "-qm", "Accepted synthetic result")
    head = git_output(root, "rev-parse", "HEAD")
    config = fixture.config_file(lambda _: None)
    fixture.config = load_config(config)
    run_id = "run-432156abcdef"
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    grant = CollectionGrant(allowed=False, policy_sha256="0" * 64)
    run = Run(
        id=run_id,
        request=Request(key="completed-export", task="fixture", mode="worktree"),
        definition=definition,
        definition_sha256=digest(definition.encode()),
        profile_id=fixture.config["_project"]["data"]["id"],
        collection=grant,
        config_path=".factory/factory.yaml",
        mode="worktree",
        source_branch="main",
        stage="archive",
        created_at=0,
        reserved=True,
        prepared_at=1,
        journal=workflow_db.DATABASE,
        base=Base(commit=base, branch="main"),
        resource_id=str(root),
        start_attempt_id="a" * 32,
        result=Result(outcome="completed", reason="Fixture accepted", accepted_sha=head),
    )
    host_marker = "synthetic-external-host-marker"
    receiver_marker = "synthetic-external-receiver-marker"
    host_settings = root / ".factory/hosts.local.yaml"
    host_settings.parent.mkdir(exist_ok=True)
    host_settings.write_text(host_marker)
    (root / run.config_path).write_bytes(config.read_bytes())
    receiver = tmp_path / receiver_marker
    registry = Registry(root)
    registry.submit(run.request, run.config_path, lambda: run)
    owner_id = registry.project_id()
    assert owner_id is not None
    atomic_json(
        receiver / "start.json",
        Binding(
            run_id=run_id,
            workspace=str(root),
            task=run.request.task,
            mode="worktree",
            config_path=str(config),
            source_branch="main",
            profile_id=run.profile_id,
            collection=grant,
            worker_scope=WorkerScope(
                address=RunAddress(factory_id=owner_id, run_id=run_id),
                resource_id=str(root),
                start_attempt_id="a" * 32,
            ),
        ).model_dump(mode="json"),
    )
    (receiver / "private-settings").write_text(receiver_marker)
    monkeypatch.setattr("factory.isolated_runs.history.load_config", lambda _: fixture.config)
    monkeypatch.setattr("factory.runtime.workflow.managed_worker_admission", lambda *_: False)
    monkeypatch.setattr("factory.runtime.workflow.accepted_commit", lambda *_: head)
    monkeypatch.setattr(
        "factory.runtime.scheduling.lifecycle_graph.accepted_commit", lambda *_: head
    )
    with use_environment({**settings(), CONTROL: str(receiver), "OTEL_SDK_DISABLED": "true"}):
        assert fixture.init()["run_id"] == run_id
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        assert fixture.verify()["outcome"] == "PASS"
        fixture.ledger.accept("accept-label")
        lifecycle_graph.archive(
            fixture.ledger, "completed", "Fixture accepted", None, accepted_sha=head
        )
    source = workflow_db.database_path(root)
    accepted = accept_result(root, run, local_closure_fixture(root, root, source, run), None, root)
    assert accepted.evidence.kind == "journal" and accepted.evidence.teacher_seed_id
    key = accepted.evidence.teacher_seed_id
    with workflow_db.database(root, control=True) as db:
        seed = graph_documents.read(db, "teacher-seed", key)
        assert isinstance(seed, dict) and seed["kind"] == "accept" and seed["incident"] == run_id
        assert db.execute("SELECT id FROM teacher_jobs").fetchall() == [
            (fixture.ledger.read()["final_teacher_event"],)
        ]
    target = tmp_path / "completed"
    initial = export_result(root, run_id, target)
    with workflow_db.database(root, control=True) as db:
        db.execute(
            "UPDATE teacher_jobs SET done=1,resolution='project queue updated' WHERE incident=?",
            (run_id,),
        )
    next_export = export_result(root, run_id, tmp_path / "completed-again")
    assert verify_export(target, run_id, result_id=accepted.result_id) == initial
    sentinel = "/private/factory-verify-export-staging/synthetic-marker"
    for name, failure, phase in (
        ("verify_portable_git", GitArchiveError(sentinel), "Git"),
        ("_workflow_members", sqlite3.DatabaseError(sentinel), "workflow"),
    ):
        with patch(f"factory.isolated_runs.result_export.{name}", side_effect=failure):
            with pytest.raises(Invalid, match=f"Portable {phase} verification failed") as error:
                verify_export(target, run_id)
        assert "synthetic-marker" not in json.dumps({"error": str(error.value)})
    assert next_export.result_id == initial.result_id
    assert initial.receipt == accepted and initial.receipt.result.accepted_sha == head
    assert [member.name for member in initial.members] == ["result.bundle", "workflow.sqlite3"]
    assert {path.name for path in target.iterdir()} == {
        "manifest.json",
        "result.bundle",
        "workflow.sqlite3",
    }
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    for path in target.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        body = path.read_bytes()
        assert host_marker.encode() not in body and receiver_marker.encode() not in body
    with closing(sqlite3.connect(target / "workflow.sqlite3")) as db:
        assert graph_documents.read(db, "teacher-seed", key) == seed
        for table in ("teacher_jobs", "isolated_hosts", "isolated_runs", "incoming_artifacts"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
