"""Exercise authenticated project storage with real SQLite and Git checkouts."""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.database.provider import current_database
from factory.database.sqlite import artifacts, isolated_run_history, layout, review_db, workflow_db
from factory.database.sqlite.adapter import checked_sqlite_file, use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.diagnostics.diagnostic_journal import LogRow
from factory.environment import settings, use_environment
from factory.isolated_runs.binding import CONTROL, Binding, Lease
from factory.isolated_runs.contracts import (
    Base,
    CollectionGrant,
    CollectRequest,
    FrozenIntake,
    Request,
    Result,
    Run,
)
from factory.isolated_runs.history import ClosureInput, accept_result, ready_result
from factory.isolated_runs.project import git as git_text
from factory.locations import ProjectLocations, attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.processes.engine import process_lock
from factory.processes.records import ProcessRun, ProcessState
from factory.project.profile_io import fingerprint
from factory.review.report_versions import ReviewRequest, origin_identity, versioned_report
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git, make_installation

REPORT = ".factory/memory/history/fixture/report.json"


def checkout(root: Path) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "commit", "--allow-empty", "-qm", "Fixture")


def attached(tmp_path: Path) -> ProjectLocations:
    root = tmp_path.resolve() / "checkout"
    root.mkdir()
    checkout(root)
    return attach_project(make_installation(tmp_path.resolve() / "factory"), root)


def local_closure_fixture(
    root: Path,
    workspace: Path,
    source: Path,
    run: Run,
    *,
    review_store: ProjectLocations | None = None,
) -> ClosureInput:
    """Use one exact sealed SQLite snapshot as the bounded fixture transport."""
    owner = Registry(root)
    factory_id = owner.project_id()
    assert factory_id is not None and run.result is not None
    opening = CollectRequest(
        source=FactSource(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(workspace),
            start_attempt_id=run.start_attempt_id,
            generation=run.private_generation,
        ),
        profile_id=run.profile_id,
        collection=run.collection,
        request_id="a" * 32,
        purpose="closure",
        result=run.result,
    )
    checkpoint = owner.artifact_checkpoint(opening.source)
    with (
        use_project_store(review_store) if review_store is not None else nullcontext(),
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db,
    ):
        db.execute("BEGIN")
        journal = isolated_run_history.capture_closed_journal(db, workspace, opening)
        tail = (
            None
            if checkpoint.placement.same_file
            else io.BytesIO(
                b"".join(
                    part
                    for entry in journal.entries[checkpoint.next_artifact :]
                    for part in artifacts.contents(
                        db, run.id, entry.descriptor.path, entry.descriptor.sha256
                    )
                )
            )
        )
    return ClosureInput(journal, checkpoint, tail)


@pytest.mark.level("integration")
def test_parallel_projects_reopen_independent_reports(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    installation = make_installation(tmp_path.resolve() / "factory")
    projects = [WorkflowFixture(request.addfinalizer) for _ in range(2)]
    for project in projects:
        checkout(project.root)
    ready = Barrier(len(projects))

    def run(item: tuple[int, WorkflowFixture]) -> tuple[str, str]:
        index, fixture = item
        locations = attach_project(installation, fixture.root)
        with use_project_store(locations):
            registry_id = Registry(fixture.root).project_id(create=True)
            assert registry_id
            ready.wait(timeout=10)
            state = fixture.init()
            runs = current_database().runs
            runs.store_artifact(
                fixture.root, state["run_id"], Artifact(REPORT, "attachment", str(index).encode())
            )
            reference = runs.reference(fixture.root, state["run_id"])
            assert reference.source == workflow_db.DATABASE
            assert Path(reference.location) == locations.control_state / "memory/workflow.sqlite3"
            fixture.ledger.archive("cancelled", "Fixture sealed")
            return registry_id, state["run_id"]

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(run, enumerate(projects)))
    assert results[0][0] != results[1][0]
    reader = """
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from factory.database.provider import current_database
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.locations import Installation, resolve_project

home, root, run, name = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]
project = resolve_project(Installation.installed(home, cli_file=home / "engine/factory/cli.py"), root)
assert project is not None
with use_project_store(project):
    history = current_database().history
    state = history.archived_state(root, run)
    report = history.stored_evidence(root, run, name, allow_loose=False)
    assert report is not None
    print(json.dumps([Registry(root).project_id(), state["status"], report.decode()]))
"""
    for index, (fixture, (project_id, run_id)) in enumerate(zip(projects, results, strict=True)):
        wanted = [project_id, "cancelled", str(index)]
        command = [
            sys.executable,
            "-Es",
            "-c",
            reader,
            str(Path(__file__).parents[3]),
            str(installation.home.directory),
            str(fixture.root),
            run_id,
            REPORT,
        ]
        for _ in range(2 if index == 0 else 1):
            assert json.loads(subprocess.check_output(command, cwd=tmp_path, text=True)) == wanted
        assert not (fixture.root / workflow_db.DATABASE).exists()
        assert not (fixture.root / ".factory/memory/state/workflow.lock").exists()


@pytest.mark.level("integration")
def test_managed_worktree_uses_distinct_runtime_and_control_stores(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    control = attached(tmp_path)
    controller = control.workspace.root.directory
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.root.rename(tmp_path / "inputs")
    git(controller, "worktree", "add", "-q", "--detach", str(fixture.root))
    for path in (tmp_path / "inputs").iterdir():
        path.rename(fixture.root / path.name)

    run_id = "run-" + "1" * 12
    base = git_text(controller, "rev-parse", "HEAD")
    graph = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    isolated_run = Run(
        id=run_id,
        request=Request(key="same", task="b" * 64),
        definition=graph,
        definition_sha256=digest(graph.encode()),
        config_path=".factory/factory.yaml",
        mode="worktree",
        stage="queued",
        created_at=1.0,
        base=Base(commit=base, branch="main"),
        profile_id=fixture.config["_project"]["data"]["id"],
        collection=CollectionGrant(allowed=False, policy_sha256="b" * 64),
    )
    with use_project_store(control):
        registry = Registry(controller)
        registry.submit(isolated_run.request, isolated_run.config_path, lambda: isolated_run)
        registry.admit(lambda _: 1)
        owner_id = registry.project_id()

    runtime = bind_runtime(control, fixture.root, run_id)
    receiver = tmp_path.resolve() / "receiver"
    atomic_json(
        receiver / "start.json",
        Binding(
            run_id=run_id,
            workspace=str(fixture.root),
            config_path=fixture.config["_path"],
            task="fixture",
            mode="worktree",
            pilot_bundle_sha256="a" * 64,
            profile_id=isolated_run.profile_id,
            collection=isolated_run.collection,
        ).model_dump(mode="json"),
    )
    snapshot_id = "c" * 64
    policy = {"grouping": {"max_files": 4}}
    review = ProcessRun(
        run_id="code-review-" + "1" * 28,
        process="code-review",
        subject={
            "target": "linked",
            "workspace": str(fixture.root.resolve()),
            "manifest": {"snapshot_id": snapshot_id},
            "rules_policy": {**policy, "id": fingerprint(policy)},
        },
        definitions={},
        handlers={},
        state=ProcessState(phase="review"),
        revision=0,
    )
    with use_project_store(runtime):
        registry = Registry(fixture.root)
        resumed = registry.get(run_id)
        assert resumed.reserved
        assert registry.project_id() == owner_id
        assert registry.worker_lease(Lease(run_id=run_id, dispatch="e" * 32, pool="fixture"), 1)
        assert registry.worker_lease(Lease(run_id=run_id, dispatch="e" * 32, pool="fixture"), 1)
        with use_environment({**settings(), CONTROL: str(receiver)}):
            fixture.ledger.init(fixture.g, fixture.config, pilot_bundle_sha256="a" * 64)
        assert fixture.ledger.read()["run_id"] == run_id
        backend = current_database()
        assert backend.runs.has_current(fixture.root)
        assert not backend.runs.has_current(controller)
        with process_lock(fixture.root, review.run_id):
            created = backend.processes.create(fixture.root, review)
            created.state.facts["final"] = [
                {"result": {"snapshot_id": snapshot_id, "rules_policy_id": fingerprint(policy)}}
            ]
            backend.processes.save(fixture.root, created, "publish", "publish", "publish", {})
            review = backend.processes.get(fixture.root, review.run_id)
        assert backend.processes.exists(fixture.root, review.run_id)
        assert not backend.processes.exists(controller, review.run_id)
        assert backend.has_active_workflow(fixture.root / ".factory")
        runtime_db = workflow_db.database_path(fixture.root)
        runtime_review = review_db.database_path(fixture.root)

        assert runtime_db == runtime.state_home / "memory/workflow.sqlite3"
        assert runtime_review == runtime.state_home / "memory/code-review.sqlite3"
        lock = (
            runtime.state_home / "memory/process-locks" / (graph_identity(review.run_id) + ".lock")
        )
        assert lock.is_file()
        with workflow_db.database(fixture.root) as db:
            assert db.execute("SELECT count(*) FROM worker_requests").fetchone() == (0,)
        with workflow_db.database(fixture.root, control=True) as db:
            assert db.execute("SELECT count(*) FROM worker_requests").fetchone() == (1,)
        with use_environment({**settings(), CONTROL: str(receiver)}):
            lifecycle_graph.archive(fixture.ledger, "cancelled", "Fixture sealed", None)
            terminal = fixture.ledger.read()

    with use_project_store(control):
        registry = Registry(controller)
        admitted = registry.change(
            run_id,
            lambda run: run.model_copy(
                update={
                    "stage": "archive",
                    "resource_id": str(fixture.root),
                    "prepared_at": 1.0,
                    "journal": workflow_db.DATABASE,
                    "result": Result(outcome="cancelled", reason="Fixture sealed"),
                    "intake": FrozenIntake(
                        graph=terminal["graph"],
                        graph_sha256=graph_identity(terminal["graph"]),
                        policy_sha256="b" * 64,
                        source_files={},
                        proposal_id="b" * 64,
                    ),
                }
            ),
        )
        with patch("factory.isolated_runs.history.load_config", return_value=fixture.config):
            prepared = local_closure_fixture(controller, fixture.root, runtime_db, admitted)
            receipt = accept_result(controller, admitted, prepared, None, fixture.root)
            assert receipt.git.kind == "recovery" and ready_result(controller, run_id) == receipt
        assert (
            current_database().history.archived_state(controller, run_id)["status"] == "cancelled"
        )
        assert not current_database().processes.exists(controller, review.run_id)
        review_projection = tmp_path / "review.sqlite3"
        reference, _ = versioned_report(review)
        requested = ReviewRequest(
            parent=run_id,
            workspace=str(fixture.root.resolve()),
            origin=origin_identity(review),
            snapshot=snapshot_id,
            managed=False,
            reports=(reference,),
            closure=None,
        )
        review_db.project_cuts(
            runtime_review, review_projection, {review.run_id: requested}, (), lambda _, __: {}
        )
        with closing(sqlite3.connect(review_projection)) as db:
            db.execute("BEGIN")
            assert db.execute("SELECT run_id FROM process_runs").fetchall() == []
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            ids = review_db.cut_ids(db)
            cut = review_db.read_cut(db, review.run_id, ids[review.run_id], requested)
            historical, _ = review_db.read_publication(db, cut, reference)
            assert historical.revision == 1

    for root in (fixture.root, controller):
        assert not (root / workflow_db.DATABASE).exists()
        assert not (root / review_db.DATABASE).exists()


@pytest.mark.level("integration")
def test_empty_and_unsafe_paths_do_not_initialize_storage(tmp_path: Path) -> None:
    control = attached(tmp_path)
    root = control.workspace.root.directory
    unrelated = tmp_path.resolve() / "other checkout"
    unrelated.mkdir()
    backend = current_database()
    with use_project_store(control):
        assert Registry(root).list() == []
        assert Registry(root).project_id() is None
        assert not backend.runs.has_current(root)
        assert not backend.has_active_workflow(root / ".factory")
        assert not backend.processes.exists(root, "code-review-" + "1" * 28)
        assert backend.processes.review_evidence(root, "absent") == []
        assert backend.diagnostics.snapshot(root) == []
        assert not backend.exports.exists(root)
        assert not list(control.control_state.rglob("*.sqlite3"))
        with pytest.raises(Invalid, match="outside the active project"):
            Registry(unrelated).project_id(create=True)

        path = workflow_db.database_path(root)
        path.parent.mkdir()
        sidecar = path.with_suffix(".sqlite3-wal")
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"foreign bytes")
        sidecar.symlink_to(foreign)
        with pytest.raises(Invalid, match="Unsafe storage file"):
            Registry(root).list()
        with pytest.raises(Invalid, match="Unsafe storage file"):
            Registry(root).project_id(create=True)
        assert foreign.read_bytes() == b"foreign bytes"
        assert not path.exists()
        sidecar.unlink()

        orphan = path.with_suffix(".sqlite3-shm")
        orphan.write_bytes(b"orphaned SQLite sidecar")
        with pytest.raises(Invalid, match="Missing SQLite database for sidecar"):
            Registry(root).project_id(create=True)
        assert orphan.read_bytes() == b"orphaned SQLite sidecar"
        assert sorted(path.parent.iterdir()) == [orphan]
        orphan.unlink()

        path.parent.rmdir()
        path.parent.touch()
        with pytest.raises(NotADirectoryError):
            Registry(root).project_id(create=True)
        path.parent.unlink()
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE unexpected (id INTEGER)")
        original = path.read_bytes()
        with pytest.raises(Invalid, match="Unsupported workflow database"):
            Registry(root).list()
        with pytest.raises(Invalid, match="Unsupported workflow database"):
            Registry(root).project_id(create=True)
        assert path.read_bytes() == original
        assert sorted(path.parent.iterdir()) == [path]
    assert not (root / ".factory").exists()
    assert not (unrelated / ".factory").exists()


@pytest.mark.level("integration")
def test_current_control_layout_rejects_both_previous_archive_fields() -> None:
    with closing(sqlite3.connect(":memory:")) as db, db:
        check_layout(db, SCHEMA, "fixture", initialize=True)
        statement = "INSERT INTO isolated_runs(run_id,request_key,record) VALUES('id','key',?)"
        for field in ("archive", "archive_sha256"):
            for value in (None, "legacy value"):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                    db.execute(statement, (json.dumps({"reserved": False, field: value}),))
        db.execute(statement, ('{"reserved":false}',))
        assert db.execute("SELECT run_id FROM isolated_runs").fetchall() == [("id",)]


@pytest.mark.parametrize("condition", ["gone", "new-leaf", "new-database", "hardlink", "wal"])
@pytest.mark.level("integration")
def test_sqlite_rollback_journal_ignores_only_a_proven_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    path = tmp_path / "workflow.sqlite3"
    path.write_bytes(b"original database")
    sidecar = path.with_suffix(".sqlite3-wal" if condition == "wal" else ".sqlite3-journal")
    sidecar.write_bytes(b"rollback journal")
    if condition == "hardlink":
        (tmp_path / "duplicate").hardlink_to(sidecar)
    stat_leaf = Path.lstat

    def lstat(leaf: Path) -> os.stat_result:
        observed = stat_leaf(leaf)
        if leaf == sidecar and condition != "hardlink":
            leaf.unlink()
            if condition == "new-leaf":
                leaf.write_bytes(b"replacement journal")
            if condition == "new-database":
                replacement = path.with_suffix(".new")
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            fields = list(observed)
            fields[3] = 0  # st_nlink as observed during APFS rollback-journal unlink.
            return os.stat_result(fields)
        return observed

    monkeypatch.setattr(Path, "lstat", lstat)
    if condition == "gone":
        assert checked_sqlite_file(path) == path
        assert not sidecar.exists()
    else:
        with pytest.raises(Invalid, match="Unsafe storage file"):
            checked_sqlite_file(path)
    assert path.read_bytes() == b"original database"


@pytest.mark.level("integration")
@pytest.mark.parametrize("outcome", ["commit", "appeared", "unsupported", "replacement"])
def test_preflight_checks_first_publication_after_observing_its_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    path = tmp_path / "workflow.sqlite3"
    with closing(sqlite3.connect(path)) as writer:
        check_layout(writer, SCHEMA, "fixture", initialize=True)
        if outcome == "unsupported":
            writer.execute("CREATE TABLE unexpected (id INTEGER)")
        checked = layout._checked_files

        def commit_after_stat(selected: Path) -> layout._StoreFiles:
            files = checked(selected)
            if writer.in_transaction:
                assert files[0] is not None and files[0].st_size == 0
                assert files[2] == (True, False, False)
                writer.commit()
                if outcome == "appeared":
                    # The main stat preceded creation, the journal stat followed it.
                    return None, None, files[2]
                if outcome == "replacement":
                    replacement = path.with_suffix(".replacement")
                    replacement.write_bytes(path.read_bytes())
                    replacement.replace(path)
            return files

        monkeypatch.setattr(layout, "_checked_files", commit_after_stat)
        if outcome in {"commit", "appeared"}:
            layout.preflight_recovery(path, SCHEMA, "fixture", 5)
        else:
            problem = "Unsupported fixture" if outcome == "unsupported" else "Storage changed"
            with pytest.raises(sqlite3.DatabaseError, match=problem):
                layout.preflight_recovery(path, SCHEMA, "fixture", 5)
        assert not writer.in_transaction


@pytest.mark.level("integration")
@pytest.mark.parametrize("outcome", ["unsupported", "replacement", "rollback"])
def test_preflight_resamples_empty_main_when_first_journal_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    path = tmp_path / "workflow.sqlite3"
    journal = path.with_suffix(".sqlite3-journal")
    with closing(sqlite3.connect(path)) as writer:
        check_layout(writer, SCHEMA, "fixture", initialize=True)
        writer.execute("CREATE TABLE unexpected (id INTEGER)")
        lstat = Path.lstat
        main_stats = 0

        def finish_before_journal_stat(leaf: Path) -> os.stat_result:
            nonlocal main_stats
            if leaf == path:
                main_stats += 1
            if leaf == journal and main_stats == 2 and writer.in_transaction:
                assert lstat(path).st_size == 0
                if outcome == "rollback":
                    writer.rollback()
                else:
                    writer.commit()
                    if outcome == "replacement":
                        replacement = path.with_suffix(".replacement")
                        replacement.touch()
                        replacement.replace(path)
            return lstat(leaf)

        monkeypatch.setattr(Path, "lstat", finish_before_journal_stat)
        if outcome == "rollback":
            layout.preflight_recovery(path, SCHEMA, "fixture", 5)
            assert path.stat().st_size == 0
        else:
            problem = "Unsupported fixture" if outcome == "unsupported" else "Storage changed"
            with pytest.raises(sqlite3.DatabaseError, match=problem):
                layout.preflight_recovery(path, SCHEMA, "fixture", 5)
        assert not writer.in_transaction


@pytest.mark.level("integration")
def test_preflight_rejects_unpublished_orphan_without_changing_it(tmp_path: Path) -> None:
    path = tmp_path / "workflow.sqlite3"
    journal = path.with_suffix(".sqlite3-journal")
    journal.write_bytes(b"orphan")
    for present in (False, True):
        if present:
            path.touch()
        with pytest.raises(sqlite3.DatabaseError, match="Missing SQLite database for sidecar"):
            layout.preflight_recovery(path, SCHEMA, "fixture", 0.01)
        assert journal.read_bytes() == b"orphan"
        assert path.exists() == present
        if present:
            assert path.read_bytes() == b""


@pytest.mark.parametrize(
    "change",
    [
        "committed-data",
        "rollback-appears",
        "rollback-disappears",
        "new-main",
        "new-parent",
        "hardlink",
        "late-wal",
        "late-shm",
        "unsafe-rollback",
    ],
)
@pytest.mark.level("integration")
def test_preflight_allows_same_sqlite_authority_and_safe_rollback_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    path = tmp_path / "state/workflow.sqlite3"
    path.parent.mkdir()
    journal = path.with_suffix(".sqlite3-journal")
    with closing(sqlite3.connect(path)) as db, db:
        check_layout(db, SCHEMA, "fixture", initialize=True)
        db.execute("INSERT INTO graph_documents(id,kind,payload) VALUES('d','fixture','{}')")
    if change == "rollback-disappears":
        journal.touch()
    original = path.read_bytes()
    main_identity = path.stat().st_ino
    parent_identity = path.parent.stat().st_ino
    calls = 0

    with ExitStack() as cleanup:

        def change_after_layout(db: sqlite3.Connection, schema: str, name: str) -> None:
            nonlocal calls
            check_layout(db, schema, name)
            calls += 1
            if change == "committed-data":
                writer = cleanup.enter_context(closing(sqlite3.connect(path)))
                writer.execute("UPDATE graph_documents SET payload='[]' WHERE id='d'")
                cleanup.callback(writer.commit)
            elif change == "rollback-appears":
                writer = cleanup.enter_context(closing(sqlite3.connect(path)))
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE graph_documents SET payload='[]' WHERE id='d'")
                assert journal.exists()
            elif change == "rollback-disappears":
                journal.unlink()
            elif change == "new-main":
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(original)
                replacement.replace(path)
            elif change == "new-parent":
                previous = tmp_path / "old-directory"
                path.parent.rename(previous)
                path.parent.mkdir()
                (previous / path.name).rename(path)
                assert path.stat().st_ino == main_identity
                assert path.parent.stat().st_ino != parent_identity
            elif change == "hardlink":
                (tmp_path / "aliased-main").hardlink_to(path)
            elif change == "unsafe-rollback":
                journal.symlink_to(path)
            else:
                path.with_suffix(f".sqlite3-{change.removeprefix('late-')}").touch()

        read_snapshot = layout._read_snapshot

        def finish_read(
            selected: Path, inspect: Callable[[sqlite3.Connection], None], deadline: float
        ) -> None:
            read_snapshot(selected, inspect, deadline)
            if change == "committed-data":
                cleanup.close()

        monkeypatch.setattr(layout, "check_layout", change_after_layout)
        monkeypatch.setattr(layout, "_read_snapshot", finish_read)
        if change in {"committed-data", "rollback-appears", "rollback-disappears"}:
            layout.preflight_recovery(path, SCHEMA, "fixture", 5)
        else:
            with pytest.raises((ValueError, sqlite3.DatabaseError), match="changed|Unsafe"):
                layout.preflight_recovery(path, SCHEMA, "fixture", 5)
    assert calls == 1
    if change == "committed-data":
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT payload FROM graph_documents WHERE id='d'").fetchone() == (
                "[]",
            )


@pytest.mark.level("integration")
def test_unchanged_registry_list_reuses_only_header_classification(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    registry.project_id(create=True)
    with patch.object(layout, "_isolated_file_read", wraps=layout._isolated_file_read) as probe:
        assert registry.list() == []
        assert probe.call_count == 1
        for _ in range(5):
            assert registry.list() == []
        assert probe.call_count == 1

        path = workflow_db.database_path(tmp_path, control=True)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("CREATE TABLE incompatible (id INTEGER)")
        with pytest.raises(Invalid, match="Unsupported workflow database"):
            registry.list()
        assert probe.call_count == 2


@pytest.mark.parametrize("compatible", [True, False])
@pytest.mark.level("integration")
def test_quiet_wal_recovery_inspects_only_a_private_copy(tmp_path: Path, compatible: bool) -> None:
    path = tmp_path / "workflow.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        if compatible:
            check_layout(db, SCHEMA, "fixture", initialize=True)
        else:
            db.execute("CREATE TABLE incompatible (id INTEGER)")
    assert set(tmp_path.iterdir()) == {path}
    original = path.read_bytes()
    original_key = path.stat().st_ino
    with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens:
        if compatible:
            layout.preflight_recovery(path, SCHEMA, "fixture", 1)
        else:
            with pytest.raises(sqlite3.DatabaseError, match="Unsupported fixture"):
                layout.preflight_recovery(path, SCHEMA, "fixture", 1)
    (uri,) = [call.args[0] for call in opens.call_args_list if call.args[0] != ":memory:"]
    assert uri.endswith("/store?mode=ro")
    assert not uri.startswith(path.as_uri())
    assert set(tmp_path.iterdir()) == {path}
    assert path.stat().st_ino == original_key
    assert path.read_bytes() == original


@pytest.mark.parametrize("case", ["late-journal", "new-parent"])
@pytest.mark.level("integration")
def test_wal_preflight_rechecks_parent_and_late_rollback_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    path = directory / "workflow.sqlite3"
    journal = path.with_suffix(".sqlite3-journal")
    with ExitStack() as fixtures:
        writer = fixtures.enter_context(closing(sqlite3.connect(path)))
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        check_layout(writer, SCHEMA, "fixture", initialize=True)
        writer.commit()
        original_inode = path.stat().st_ino
        if case == "late-journal":
            writer.close()
            assert set(directory.iterdir()) == {path}

        def change_after_layout(db: sqlite3.Connection, schema: str, name: str) -> None:
            check_layout(db, schema, name)
            if case == "late-journal":
                journal.touch()
            else:
                previous = tmp_path / "previous"
                directory.rename(previous)
                directory.mkdir()
                for file in previous.iterdir():
                    file.rename(directory / file.name)

        monkeypatch.setattr(layout, "check_layout", change_after_layout)
        problem = "Conflicting SQLite sidecars" if case == "late-journal" else "Storage changed"
        with pytest.raises(sqlite3.DatabaseError, match=problem):
            layout.preflight_recovery(path, SCHEMA, "fixture", 5)
        assert path.stat().st_ino == original_inode
        if case == "late-journal":
            assert set(directory.iterdir()) == {path, journal}


@pytest.mark.level("integration")
def test_cache_journal_and_export_follow_the_same_binding(tmp_path: Path) -> None:
    control = attached(tmp_path)
    root = control.workspace.root.directory
    backend = current_database()
    with use_project_store(control):
        files = {".factory/memory/lessons/project/lesson.md": b"lesson contents"}
        hits, _ = backend.lessons.search(
            root, files, ("guide",), lambda _path, _raw: ("lesson", "guide")
        )
        assert hits == list(files)
        backend.diagnostics.prepare(root)
        backend.diagnostics.append(
            root, "request", [LogRow('{"message":"fixture"}', None, None)], 1
        )
        assert backend.diagnostics.snapshot(root) == ['{"message":"fixture"}']
        assert Registry(root).project_id(create=True)
        assert backend.exports.exists(root)
        cursor, watermark = backend.exports.checkpoint(root, "fixture")
        assert cursor.sequence == cursor.span_offset == watermark == 0
        assert cursor.pending_digest is None
        assert backend.retro.list_findings(root, "fixture") == ()
    assert {
        path.relative_to(control.control_state).as_posix()
        for path in control.control_state.rglob("*.sqlite3")
    } == {
        "memory/cache/lessons.sqlite3",
        "memory/workflow.sqlite3",
        "diagnostics/journal.sqlite3",
    }
    assert not (root / ".factory").exists()


@pytest.mark.level("integration")
def test_stale_predecessor_rolls_back_publication_in_the_bound_database(tmp_path: Path) -> None:
    control = attached(tmp_path)
    root = control.workspace.root.directory
    repo = current_database().processes

    def planning(symbol: str) -> ProcessRun:
        return ProcessRun(
            run_id="planning-" + symbol * 28,
            process="planning",
            subject={"target": symbol},
            definitions={},
            handlers={},
            revision=0,
            state=ProcessState(phase="publish"),
        )

    with use_project_store(control):
        source = repo.create(root, planning("a"))
        successor = repo.create(root, planning("b"))
        before = [source.model_copy(deep=True), successor.model_copy(deep=True)]
        result = {"transfer": {"predecessor_id": source.run_id, "successor_id": successor.run_id}}
        source.revision = 1
        source.state.terminal = "transferred"
        successor.state.terminal = "completed"
        with pytest.raises(Invalid, match="advanced or closed"):
            repo.save(root, successor, "publish", "publish", "publish", result, predecessor=source)
        physical = workflow_db.database_path(root)

    with closing(sqlite3.connect(physical.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute(
            "SELECT revision,closed FROM process_runs ORDER BY run_id"
        ).fetchall() == [
            (0, 0),
            (0, 0),
        ]
        assert db.execute("SELECT count(*) FROM process_transitions").fetchone() == (0,)

    with use_project_store(control):
        assert [repo.get(root, run.run_id) for run in before] == before
        source.revision = 0
        repo.save(root, successor, "publish", "publish", "publish", result, predecessor=source)
        assert repo.get(root, source.run_id).state.terminal == "transferred"
        assert repo.get(root, successor.run_id).state.terminal == "completed"
        assert len(repo.history(root, source.run_id)) == 1
        assert len(repo.history(root, successor.run_id)) == 1
    assert not (root / ".factory").exists()


@pytest.mark.level("integration")
@pytest.mark.parametrize("authority", ("checkout", "git", "installation", "storage"))
def test_bound_store_and_lock_refuse_replaced_directories(tmp_path: Path, authority: str) -> None:
    control = attached(tmp_path)
    root = control.workspace.root.directory
    active = {
        "checkout": root,
        "git": control.workspace.git_dir.directory,
        "installation": control.installation.home.directory,
        "storage": control.control_state,
    }[authority]
    moved = active.with_name(active.name + ".moved")
    lock_name = "planning-" + "a" * 28
    with use_project_store(control):
        registry = Registry(root)
        assert registry.project_id(create=True)
        process_transition = process_lock(root, lock_name)
        workflow_transition = RunJournal(root).locked()
        active.rename(moved)
        shutil.copytree(moved, active)
        with pytest.raises(Invalid, match="Storage authority changed"):
            registry.project_id()
        for transition in (process_transition, workflow_transition):
            with pytest.raises(Invalid, match="Storage authority changed"), transition:
                pytest.fail("Transition acquired the replaced store's lock")
    for directory in (active, moved):
        assert not list(directory.rglob(graph_identity(lock_name) + ".lock"))
        assert not list(directory.rglob("workflow.lock"))


@pytest.mark.level("integration")
def test_bound_runtime_refuses_changed_git_pointer(tmp_path: Path) -> None:
    control = attached(tmp_path)
    root = control.workspace.root.directory
    linked = tmp_path.resolve() / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(linked))
    runtime = bind_runtime(control, linked, "run-" + "d" * 12)
    with use_project_store(runtime):
        registry = Registry(linked)
        assert registry.project_id(create=True)
        marker = linked / ".git"
        marker.write_text("gitdir: ../another-worktree\n")
        with pytest.raises(Invalid, match="Storage authority changed"):
            registry.project_id()
        with pytest.raises(Invalid, match="Storage authority changed"):
            with process_lock(linked, "code-review-" + "a" * 28):
                pytest.fail("Transition acquired a lock for a changed worktree")
