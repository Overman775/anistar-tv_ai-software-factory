"""The relocated files, logical archive keys and readers share one project binding."""

import argparse
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.adapters.acpx_adapter import install_connection, run_operation
from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.sqlite import (
    graph_documents,
    review_db,
    sqlite_history_repository,
    sqlite_lesson_trace_repository,
    sqlite_process_repository,
    sqlite_teacher_job_repository,
    workflow_db,
)
from factory.database.sqlite.adapter import storage_file, use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import settings, use_environment
from factory.graphs.definition import load as load_definitions
from factory.isolated_runs.binding import CONTROL, Binding, Lease
from factory.isolated_runs.contracts import (
    Base,
    CollectionGrant,
    FrozenIntake,
    Request,
    Result,
    Run,
)
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.history import (
    accept_result,
    ready_result,
)
from factory.isolated_runs.project import git as git_output
from factory.isolated_runs.project import run_directory
from factory.isolated_runs.result_export import export_result, verify_export
from factory.isolated_runs.service import launch_generation
from factory.locations import ProjectLocations, attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.processes.configuration import process_config
from factory.processes.records import ProcessRun, ProcessState
from factory.project.initialize import initialize
from factory.project.profile_io import fingerprint, load_installed_profile, use_project_locations
from factory.review.report_versions import (
    ManagedReviewOwner,
    evidence_requests,
    origin_identity,
    versioned_report,
)
from factory.runtime import final_review
from factory.runtime.command_worker import project_check_resource
from factory.runtime.contracts import LockedGraph
from factory.runtime.graph_inputs import pin_intake_policy, propose
from factory.runtime.history.task_records import read_evidence
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.observability.export_policy import active_settings
from factory.runtime.packets.content import PACKET_REFERENCE
from factory.runtime.scheduling import intake as scheduling_intake
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from factory.runtime.workflow_graph import expand_intake_checks
from factory.runtime.workflow_sources import lock_source
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_result_export import rehash_member
from tests.factory.runtime.test_project_store import checkout, local_closure_fixture
from tests.factory.runtime.workflow_fixture import REPORT_FULL_TEST, WorkflowFixture
from tests.factory.test_locations import git, make_installation


def approve_local_project(control: ProjectLocations) -> None:
    args = argparse.Namespace(
        workspace=control.project.checkout.root.directory, preview=True, id=None, trust=None
    )
    args.trust = initialize(control.installation, args)["policy_sha256"]
    args.preview = False
    assert initialize(control.installation, args)["status"] == "ready"


def init_bound_verification(
    fixture: WorkflowFixture,
    control: ProjectLocations,
    runtime: ProjectLocations,
    *,
    source_branch: str | None = None,
) -> tuple[str, Run, Path]:
    """Initialize the fixture journal and give its command supervisor a real receiver grant."""
    root = control.workspace.root.directory
    run_id = runtime.run_id
    assert run_id is not None
    workspace = runtime.workspace.root.path
    start_attempt = "a" * 32
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    with use_project_store(runtime), use_project_locations(runtime):
        task = propose(Path(workspace), fixture.g)
    with use_project_store(runtime), use_project_locations(runtime):
        graph = expand_intake_checks(fixture.g, fixture.config)
        definitions = load_definitions(Path(fixture.config["_path"]).parent / "graphs", "implement")
        scheduling_intake.configure(graph, fixture.config, definitions)
        if final_review.settings(Path(workspace), fixture.config) is not None:
            final_review.configure_verifier(graph, fixture.config)
        locked_graph: LockedGraph = {
            **graph,
            "sources": {
                name: lock_source(Path(workspace), source)
                for name, source in graph["sources"].items()
            },
        }
    policy = load_installed_profile(control.installation, Path(workspace))
    intake = FrozenIntake(
        graph=locked_graph,
        graph_sha256=graph_identity(locked_graph),
        policy_sha256=policy["hash"],
        proposal_id=task,
        source_files={
            source["path"]: source["content_hash"]
            for source in locked_graph["sources"].values()
            if "path" in source
        },
    )
    installed_config = load_config(
        control.installation.method / "factory.yaml",
        installation=control.installation,
        workspace_root=Path(workspace),
    )
    with use_project_store(runtime), use_project_locations(runtime):
        intake = pin_intake_policy(Path(workspace), installed_config, intake)
    collection = CollectionGrant(allowed=False, policy_sha256=intake.policy_sha256)
    requested = Request(key=run_id, task=task, mode="worktree")
    run = Run(
        id=run_id,
        request=requested,
        definition=definition,
        definition_sha256=digest(definition.encode()),
        config_path=fixture.config["_path"],
        profile_id=fixture.config["_project"]["data"]["id"],
        collection=collection,
        intake=intake,
        base=Base(commit=git_output(Path(workspace), "rev-parse", "HEAD"), branch=source_branch),
        mode="worktree",
        stage="observe",
        created_at=0,
        reserved=True,
        start_attempt_id=start_attempt,
        resource_id=workspace,
        source_branch=source_branch,
    )
    registry = Registry(root)
    with use_project_store(control), use_project_locations(control):
        registry.submit(requested, run.config_path, lambda: run)
        run = registry.reserve_copy(run, Path(workspace))
        factory_id = registry.project_id()
        directory = run_directory(root, run_id) / "receiver"
    assert run.copy_grant is not None and factory_id is not None
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    binding = Binding(
        run_id=run_id,
        config_path=fixture.config["_path"],
        workspace=workspace,
        task=task,
        mode="worktree",
        source_branch=source_branch,
        resource_id=workspace,
        start_attempt_id=start_attempt,
        copy_token=run.copy_grant.token,
        base_sha=run.base.commit if run.base is not None else None,
        profile_id=run.profile_id,
        collection=run.collection,
        intake=intake,
        worker_scope=WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run_id),
            resource_id=workspace,
            start_attempt_id=start_attempt,
        ),
    )
    address = directory / "start.json"
    atomic_json(address, binding.model_dump(mode="json"))
    with use_project_store(runtime), use_environment({**settings(), CONTROL: str(directory)}):
        state = fixture.init()
        assert state["run_id"] == run_id
        assert state["graph"] == intake.graph
    atomic_json(
        address,
        binding.model_copy(
            update={
                "local_generation": launch_generation(control.installation),
                "intake": intake,
                "collection": collection,
            }
        ).model_dump(mode="json"),
    )
    return run_id, run, directory


def start_bound_author(fixture: WorkflowFixture, run_id: str, directory: Path) -> None:
    planned = fixture.ledger.claim("write-label", dry_run=True)
    dispatch, pool = planned["ticket"], planned["pool"]
    assert isinstance(dispatch, str) and isinstance(pool, str)
    lease = Lease(run_id=run_id, dispatch=dispatch, pool=pool)
    assert Registry(fixture.root).worker_lease(lease, 1)
    leases = directory / "leases"
    leases.mkdir(mode=0o700, exist_ok=True)
    atomic_json(leases / f"{dispatch}.granted", lease.model_dump(mode="json"))
    fixture.start("write-label", handle=f"{run_id}-author-e0")


@pytest.mark.level("integration")
def test_bound_artifacts_seal_clean_and_read_after_restart(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    project = WorkflowFixture(request.addfinalizer)
    method = project.config_file(lambda _: None)
    child = method.parent / "graphs/implement-recovery.yaml"
    original_child = child.read_text()
    variant_child = original_child.replace(
        "stopped, priority: 50, target: wait_owner", "stopped, priority: 50, target: repair"
    ).replace(
        "terminal_worker, priority: 20, target: repair",
        "terminal_worker, priority: 20, target: wait_owner",
    )
    assert variant_child != original_child
    child.write_text(variant_child)
    project.config = load_config(method)
    checkout(project.root)
    tracked_profile = b"factory: current\nid: fixture\n# source profile at the recorded Git base\n"
    profile_path = project.root / ".factory/project.yaml"
    profile_path.parent.mkdir(exist_ok=True)
    profile_path.write_bytes(tracked_profile)
    marker = project.root / "ancestor-only.txt"
    marker.write_text("retained ancestor bytes\n")
    git(project.root, "add", "-f", ".factory/project.yaml", marker.name)
    git(project.root, "commit", "-qm", "Preserve ancestor and tracked profile")
    git(project.root, "rm", marker.name)
    git(project.root, "commit", "-qm", "Drop ancestor-only marker")
    installation = LocalShell(tmp_path / "installation", tmp_path).home
    controlling = attach_project(installation, project.root)
    approve_local_project(controlling)
    locations = bind_runtime(controlling, project.root, "run-123456789abc")
    project.require_fixture_review()
    (registered,) = project.verification_commands
    project.register_checks(
        {
            **registered,
            "execution": {
                **registered["execution"],
                "argv": [sys.executable, "-c", "print('bound output'); " + REPORT_FULL_TEST],
            },
        }
    )
    run_id, admitted, directory = init_bound_verification(project, controlling, locations)
    assert admitted.copy_grant is not None
    request.addfinalizer(admitted.copy_grant.release)
    with use_project_store(locations), use_environment({**settings(), "OTEL_SDK_DISABLED": "true"}):
        assert not active_settings(project.root)
        with (
            use_project_locations(locations),
            use_environment({**settings(), CONTROL: str(directory)}),
        ):
            start_bound_author(project, run_id, directory)
            packet = project.ledger.prepare_packet("write-label")
            packet_ref = PACKET_REFERENCE.validate_python(
                {
                    key: packet[key]
                    for key in (
                        "path",
                        "sha256",
                        "run_id",
                        "node_id",
                        "dispatch_id",
                        "source_hash",
                        "revision",
                    )
                }
            )
            handle = packet["recipient"]
            issued = project.ledger.issue_file("write-label", packet_ref, recipient=handle)
            physical = Path(issued["read_path"])
            assert physical == storage_file(project.root, packet_ref["path"])
            assert physical != project.root / packet_ref["path"]
            packet_body = read_evidence(project.root, packet_ref["path"], run_id=run_id)
            assert physical.read_bytes() == packet_body
            project.ledger.confirm_file(
                "write-label", packet_ref, issued["acknowledgement"], recipient=handle
            )
            lesson = {"id": "fixture-lesson", "revision": "a" * 64, "result": "Used"}
            for query in ("source query", "second source query"):
                sqlite_lesson_trace_repository.record_search(
                    project.root,
                    run_id,
                    packet_ref["dispatch_id"],
                    query,
                    1,
                    [{"id": lesson["id"], "scope": "factory", "revision": lesson["revision"]}],
                    None,
                    "c" * 64,
                )
            report = project.report("write-label", applied_lessons=[lesson])
            project.ledger.finish("write-label", report)
            report_ref = project.ledger.read()["nodes"]["write-label"]["report_ref"]
            ticket = project.ledger.next_actions()["verification_tickets"]["verify-label"]
            verification = project.verify()
        assert verification["outcome"] == "PASS"
        assert len(project.ledger.read()["executions"]) == 1
        receipt = project.ledger.read()["executions"][verification["receipts"]["behavior"]]
        log = storage_file(project.root, receipt["output"])
        original = log.read_bytes()
        assert b"bound output" in original

        snapshot = "c" * 64
        review_owner = ManagedReviewOwner(run_id, "review-change", snapshot, "d" * 64)
        review_id = review_owner.review_id
        policy = {"grouping": {"max_files": 4}}
        review = ProcessRun(
            run_id=review_id,
            process="code-review",
            subject={
                "manifest": {"snapshot_id": snapshot},
                "rules_policy": {**policy, "id": fingerprint(policy)},
                "workspace": str(project.root.resolve()),
                "implement_parent": run_id,
            },
            definitions={"code-review": (FACTORY_ROOT / "graphs/code-review.yaml").read_text()},
            handlers={},
            state=ProcessState(phase="reviewing"),
            revision=0,
        )
        sqlite_process_repository.create(project.root, review)
        review.state.facts["final"] = [
            {"result": {"snapshot_id": snapshot, "rules_policy_id": fingerprint(policy)}}
        ]
        sqlite_process_repository.save(project.root, review, "publish", "publish", "publish", {})
        review = sqlite_process_repository.get(project.root, review_id)
        review_ref, _ = versioned_report(review)
        terminal = {"terminal": "cancelled", "reason": "fixture ended", "cancelled_by": run_id}
        review.state.terminal = "cancelled"
        review.state.facts.update(reason=terminal["reason"], cancelled_by=terminal["cancelled_by"])
        sqlite_process_repository.save(project.root, review, "cancel", "cancel", "cancel", terminal)
        with project.ledger.locked():
            state = project.ledger.read()
            state["final_review"] = {"launch": "auto", "mode": "auto", "base_sha": None}
            state["review_bindings"] = {
                "review-change": {
                    "key": review_owner.key,
                    "snapshot_id": snapshot,
                    "obligations": "d" * 64,
                    "review_id": review_id,
                    "report": review_ref,
                }
            }
            project.ledger.save(
                state,
                "review_linked",
                node="review-change",
                handoff=review_id,
                request_id=review_owner.key,
                review_origin_id=origin_identity(review),
                review_snapshot_id=snapshot,
                review_report=review_ref,
                sha256=review_ref["sha256"],
            )
        log.unlink()
        with pytest.raises(Invalid, match="stale engine verification"):
            project.ledger.verify("verify-label", ticket)
        assert project.ledger.read()["nodes"]["verify-label"]["status"] == "done"
        log.write_bytes(original)
        assert project.ledger.verify("verify-label", ticket) == verification
        assert len(project.ledger.read()["executions"]) == 1
        profile_path.unlink()
        assert not profile_path.exists()
        project.ledger.archive("cancelled", "fixture ended")
        inventory = sqlite_history_repository.inventory(project.root, run_id)
        sqlite_history_repository.check_inventory(project.root, inventory)
        assert inventory.files[receipt["output"]] == digest(original)
        assert f".factory/memory/history/{run_id}/usage.acpx.json" in inventory.files
        assert inventory.files[packet_ref["path"]] == digest(packet_body)
        assert report_ref["path"] in inventory.files

        original_database = workflow_db.database_path(project.root)
        locked_graph = project.ledger.read()["graph"]
        assert admitted.intake is not None and admitted.intake.graph == locked_graph
        base = git_output(project.root, "rev-parse", "HEAD")
        with use_project_store(controlling), use_project_locations(controlling):
            run = Registry(project.root).change(
                run_id,
                lambda record: record.model_copy(
                    update={
                        "stage": "archive",
                        "prepared_at": 1.0,
                        "base": Base(commit=base, branch="main"),
                        "journal": workflow_db.DATABASE,
                        "result": Result(outcome="cancelled", reason="fixture ended"),
                    }
                ),
            )
            environment = Environment(project.root, run)
            with (
                patch(
                    "factory.isolated_runs.history.control_config_path",
                    return_value=Path(run.config_path),
                ),
                patch("factory.isolated_runs.history.load_config", return_value=project.config),
            ):
                prepared = local_closure_fixture(
                    project.root, project.root, original_database, run, review_store=locations
                )
                definitions = prepared.journal.state["definitions"]
                assert (
                    isinstance(definitions, dict)
                    and definitions["implement-recovery"] == variant_child
                )
                for replacement in (None, original_child):
                    changed = dict(definitions)
                    if replacement is None:
                        del changed["implement-recovery"]
                    else:
                        changed["implement-recovery"] = replacement
                    altered = prepared.journal.model_copy(
                        update={
                            "state": {**prepared.journal.state, "definitions": changed},
                        }
                    )
                    with pytest.raises(Invalid, match="Pinned workflow definition set differs"):
                        accept_result(
                            project.root,
                            run,
                            replace(prepared, journal=altered),
                            environment,
                            project.root,
                        )
                accepted = accept_result(project.root, run, prepared, environment, project.root)
                assert accept_result(project.root, run, None, None, None) == accepted
                assert ready_result(project.root, run.id) == accepted
                owner_state = sqlite_history_repository.archived_state(project.root, run_id)
                assert owner_state["definitions"] == definitions
                [linked_review] = accepted.reviews
                requests, _ = evidence_requests(owner_state)
                with review_db.database(project.root, write=True) as db:
                    db.execute("BEGIN IMMEDIATE")
                    cut = review_db.read_cut(
                        db, review.run_id, linked_review.cut_id, requests[review.run_id]
                    )
                    assert (
                        graph_documents.read(db, "process-definitions", cut.definitions_id)
                        == review.definitions
                    )
                    assert cut.publications[0].revision == 1
                    assert cut.reconciliation is not None
                    assert cut.reconciliation.revision == 2
                    assert cut.transitions[-1].revision == 2
                    kind, payload = db.execute(
                        "DELETE FROM graph_documents WHERE id=? RETURNING kind,payload",
                        (linked_review.cut_id,),
                    ).fetchone()
                with pytest.raises(Invalid, match="Unknown graph input"):
                    accept_result(project.root, run, None, None, None)
                assert Registry(project.root).get(run.id).reserved
                with review_db.database(project.root, write=True) as db:
                    graph_documents.import_document(db, kind, linked_review.cut_id, payload)
                assert ready_result(project.root, run.id) == accepted
                finished = Registry(project.root).finalize(run_id)
                assert finished.finished_at is not None and finished.result_id == accepted.result_id
                child.write_text(original_child)
                package = tmp_path / "package"
                with workflow_db.database(project.root, control=True) as db:
                    db.execute("PRAGMA defer_foreign_keys=ON")
                    for table, column in (
                        ("artifacts", "artifact_id"),
                        ("packet_deliveries", "artifact_id"),
                        ("report_lessons", "report_id"),
                        ("lesson_searches", "id"),
                        ("lesson_hits", "search_id"),
                        ("lesson_search_evidence", "search_id"),
                    ):
                        db.execute(f"UPDATE {table} SET {column}={column}+1000")
                    db.execute(
                        """INSERT INTO runs(run_id,status,revision,workspace,current,origin)
                           VALUES ('unrelated-variant','cancelled',1,?,0,'direct')""",
                        (str(project.root),),
                    )
                teacher = TeacherJob(kind="user", incident=run_id, source="fixture evaluation")
                with workflow_db.database(project.root, control=True) as db:
                    sqlite_teacher_job_repository.insert_event(db, teacher, eligible=False)
                manifest = export_result(project.root, run_id, package)
                with workflow_db.database(project.root, control=True) as db:
                    db.execute(
                        "UPDATE teacher_jobs SET done=1,resolution=? WHERE id=?",
                        ("updated on the project only", teacher.key()),
                    )
                repeated = export_result(project.root, run_id, tmp_path / "repeated")
                assert repeated.result_id == manifest.result_id
                assert repeated.receipt == manifest.receipt
                assert manifest.receipt == accepted
                assert {member.name for member in manifest.members} == {
                    "workflow.sqlite3",
                    "review.sqlite3",
                    "result.bundle",
                }
                checked_copy = tmp_path / "checked-copy"
                sqlite_history_repository.export(
                    project.root, run_id, receipt["output"], checked_copy
                )
                assert checked_copy.read_bytes() == original
                with pytest.raises(FileExistsError):
                    sqlite_history_repository.export(
                        project.root, run_id, receipt["output"], checked_copy
                    )
                assert checked_copy.read_bytes() == original
                assert read_evidence(project.root, receipt["output"], run_id=run_id) == original
            assert not (environment.directory.parent / "archive").exists()

        sealed = project.ledger.read()
        with pytest.raises(Invalid, match="Control owns cleanup for a managed run"):
            project.ledger.clean()

        log.write_bytes(b"changed")
        with pytest.raises(Invalid, match="Working artifact changed"):
            sqlite_history_repository.cleanup_paths(project.root, sealed)
        assert project.ledger.read()["run_id"] == run_id
        log.unlink()
        other = tmp_path / "other.log"
        other.write_bytes(original)
        log.symlink_to(other)
        with pytest.raises(Invalid, match="Symlink path"):
            sqlite_history_repository.cleanup_paths(project.root, sealed)
        assert project.ledger.read()["run_id"] == run_id
        assert other.read_bytes() == original
        log.unlink()
        log.write_bytes(original)
        assert log in sqlite_history_repository.cleanup_paths(project.root, sealed)
        shutil.move(locations.state_home, tmp_path / "released-runtime")
        assert not log.exists() and not log.parent.exists()
        profile_path.parent.rmdir()
        assert not (project.root / ".factory").exists()

        reader = tmp_path / "fresh-reader"
        target = reader / workflow_db.DATABASE
        target.parent.mkdir(parents=True)
        with use_project_store(controlling), use_project_locations(controlling):
            with workflow_db.read_only(), workflow_db.database(project.root, control=True) as owner:
                with closing(sqlite3.connect(target)) as destination:
                    owner.backup(destination)
        bad_reader = tmp_path / "corrupt"
        bad = bad_reader / workflow_db.DATABASE
        bad.parent.mkdir(parents=True)
        with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(bad)) as db:
            source.backup(db)
            with db:
                db.execute(
                    "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                    (b"changed", digest(original)),
                )
    with closing(sqlite3.connect(package / "workflow.sqlite3")) as db:
        assert db.execute("SELECT run_id,origin FROM runs").fetchall() == [(run_id, "managed")]
        assert not db.execute("SELECT 1 FROM isolated_runs").fetchall()
        assert not db.execute("SELECT 1 FROM teacher_jobs").fetchall()
        assert db.execute("SELECT max(artifact_id) FROM artifacts").fetchone()[0] < 1000
        assert db.execute("SELECT id FROM lesson_searches ORDER BY id").fetchall() == [(1,), (2,)]
        assert db.execute("SELECT count(*) FROM lesson_hits").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM report_lessons").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM packet_deliveries").fetchone() == (1,)
        assert db.execute(
            "SELECT yaml FROM workflow_definitions WHERE graph_id='implement-recovery'"
        ).fetchone() == (variant_child,)
        assert db.execute(
            "SELECT body FROM artifact_blobs WHERE sha256=?", (digest(original),)
        ).fetchone() == (original,)
    for case, statement, params in (
        ("missing", "DELETE FROM workflow_definitions WHERE graph_id=?", ("implement-recovery",)),
        (
            "substituted",
            "UPDATE workflow_definitions SET yaml=?,sha256=? WHERE graph_id=?",
            (original_child, digest(original_child.encode()), "implement-recovery"),
        ),
        ("unreachable", "INSERT INTO artifact_blobs VALUES (?,?)", (digest(b"unused"), b"unused")),
    ):
        corrupted = tmp_path / case
        shutil.copytree(package, corrupted)
        with closing(sqlite3.connect(corrupted / "workflow.sqlite3")) as db, db:
            db.execute(statement, params)
        rehash_member(corrupted, "workflow.sqlite3")
        with pytest.raises(Invalid, match="Portable workflow verification failed"):
            verify_export(corrupted, run_id)
    missing_terminal = tmp_path / "missing-review-terminal"
    shutil.copytree(package, missing_terminal)
    with closing(sqlite3.connect(missing_terminal / "review.sqlite3")) as db, db:
        db.execute("DELETE FROM graph_documents WHERE id=?", (cut.transitions[-1].state_id,))
    rehash_member(missing_terminal, "review.sqlite3")
    with pytest.raises(Invalid, match="Portable Review verification failed"):
        verify_export(missing_terminal, run_id)
    excess = tmp_path / "extra-review"
    shutil.copytree(package, excess)
    with closing(sqlite3.connect(excess / "review.sqlite3")) as db, db:
        graph_documents.write(db, "process-definitions", {"foreign": "valid but unused"})
    rehash_member(excess, "review.sqlite3")
    with pytest.raises(Invalid, match="Portable Review verification failed"):
        verify_export(excess, run_id)
    for name in ("workflow.sqlite3", "review.sqlite3"):
        page_tail = tmp_path / f"trailing-{name}"
        shutil.copytree(package, page_tail)
        with (page_tail / name).open("ab") as appended:
            appended.write(b"unclaimed SQLite page".ljust(4096, b" "))
        rehash_member(page_tail, name)
        with pytest.raises(Invalid, match="SQLite image extent"):
            verify_export(page_tail, run_id, result_id=manifest.result_id)
    offline = tmp_path / "standalone"
    offline.mkdir()
    verified = subprocess.run(
        [
            sys.executable,
            "-Es",
            "-c",
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[3]); "
            "from factory.isolated_runs.result_export import verify_export; "
            "print(verify_export(Path(sys.argv[1]), sys.argv[2]).result_id)",
            str(package),
            run_id,
            str(Path(__file__).resolve().parents[3]),
        ],
        cwd=offline,
        check=False,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr
    assert verified.stdout.strip() == manifest.result_id
    repository = offline / "objects.git"
    git(offline, "init", "--bare", str(repository))
    git(repository, "bundle", "unbundle", str(package / "result.bundle"))
    assert accepted.git.kind == "recovery"
    base = accepted.git.base
    assert (
        git_output(repository, "show", f"{base}:.factory/project.yaml")
        == tracked_profile.decode().strip()
    )
    assert git_output(repository, "show", f"{base}^:ancestor-only.txt") == "retained ancestor bytes"
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[4])
from factory.runtime.history.task_records import read_evidence, read_task

root, run, output = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
assert read_task(root, 'label', run_id=run)['run_status'] == 'cancelled'
assert b'bound output' in read_evidence(root, output, run_id=run)
"""
    subprocess.run(
        [
            sys.executable,
            "-Es",
            "-c",
            probe,
            str(reader),
            run_id,
            receipt["output"],
            str(Path(__file__).resolve().parents[3]),
        ],
        check=True,
        cwd=reader,
    )
    corrupt = subprocess.run(
        [
            sys.executable,
            "-Es",
            "-c",
            probe,
            str(bad_reader),
            run_id,
            receipt["output"],
            str(Path(__file__).resolve().parents[3]),
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=bad_reader,
    )
    assert corrupt.returncode != 0 and "Artifact digest mismatch" in corrupt.stderr


@pytest.mark.level("integration")
def test_streams_and_command_ownership_are_private_to_the_project(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    installation = make_installation(tmp_path / "installation")
    project = WorkflowFixture(request.addfinalizer)
    project.fake_acp()
    checkout(project.root)
    other = tmp_path / "other"
    other.mkdir()
    checkout(other)
    selected = attach_project(installation, project.root)
    second = attach_project(installation, other)
    shared = bind_runtime(selected, project.root, "run-" + "5" * 12)
    with use_project_store(selected):
        install_connection(project.config, project.root, "zcode")
        run = project.init()["run_id"]
        project.claim("write-label")

        def transport(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            stream = kwargs["stdout"]
            assert hasattr(stream, "write")
            stream.write("ready")
            return subprocess.CompletedProcess(argv, 0)

        result = run_operation(project.ledger, "write-label", "show", run=transport)
        logical = result["stdout_ref"]
        path = Path(result["stdout"])
        assert path == storage_file(project.root, logical)
        assert path.is_relative_to(selected.control_state)
        assert not (project.root / logical).exists()
        assert read_evidence(project.root, logical, run_id=run) == b"ready"
        with project_check_resource(project.root, "first") as marker:
            lock_name = marker.with_name("project-checks.lock")
            assert lock_name.is_relative_to(selected.control_state)
            observer = """
import sys
from pathlib import Path
from factory.runtime.workflow_core import Invalid, lock
try:
    with lock(Path(sys.argv[1]), create=False):
        pass
except Invalid:
    raise SystemExit(12)
"""
            assert (
                subprocess.run(
                    [sys.executable, "-Es", "-c", observer, str(lock_name)], check=False
                ).returncode
                == 12
            )
            with use_project_store(shared), pytest.raises(Invalid, match="Ledger locked"):
                with project_check_resource(project.root, "same-shared-checkout"):
                    pytest.fail("A Shared runtime acquired a second physical lock")
            with use_project_store(second), project_check_resource(other, "second") as distinct:
                assert distinct.is_relative_to(second.control_state)
                matching = storage_file(other, logical)
                matching.parent.mkdir(parents=True, exist_ok=True)
                matching.write_bytes(b"independent")
                assert path.read_bytes() == b"ready"
        assert (
            subprocess.run(
                [sys.executable, "-Es", "-c", observer, str(lock_name)], check=False
            ).returncode
            == 0
        )
        assert process_config(project.root, None) == installation.method / "factory.yaml"
        with pytest.raises(Invalid, match="differs from the bound Factory"):
            process_config(project.root, Path(project.config["_path"]))


@pytest.mark.level("integration")
def test_retro_keeps_installed_controller_and_distinct_source(tmp_path: Path) -> None:
    from argparse import ArgumentParser

    from factory.processes import retro_run
    from tests.factory.project.test_local_config import installation_at, project_at

    installation = installation_at(tmp_path / "installation")
    controller = tmp_path / "controller"
    project_at(controller)
    checkout(controller)
    agents = controller / "AGENTS.md"
    agents.write_text("Controller instructions v1")
    source = tmp_path / "source"
    source.mkdir()
    checkout(source)
    session = source / "session.md"
    session.write_text("Only the source copy belongs to this request.")
    (controller / session.name).write_text("Controller copy with the same logical name.")
    locations = attach_project(installation, controller)
    parser = retro_run.build_parser(ArgumentParser())

    def invoke(*args: str) -> dict[str, object]:
        return retro_run.operate(parser.parse_args([*args, "--workspace", str(controller)]))

    with use_project_store(locations):
        opened = invoke(
            "init",
            "--request",
            "distinct-source",
            "--analysis-only",
            "--source-workspace",
            str(source),
            "--source-file",
            session.name,
        )
        run = ("--run", str(opened["run_id"]))
        offer = invoke("claim", *run, "--request", "first")
        identity = (*run, "--dispatch", str(offer["dispatch"]), "--handle", "fixture-retro")
        invoke("bind", *identity, "--request", "binding")
        ticket = invoke("packet", *identity)
        assert ticket["source_workspace"] == str(source)
        assert ticket["registry_workspace"] == str(controller)
        context = ticket["context"]
        assert isinstance(context, dict)
        instructions = context["instructions"]
        assert any("Controller instructions v1" in str(entry) for entry in instructions)
        assert "Controller copy with the same logical name" not in str(ticket["sources"])
        agents.write_text("Controller instructions v2")
        assert invoke("packet", *identity)["context"] == context
        session.write_text("Changed source snapshot.")
        with pytest.raises(Invalid, match="Supplied source changed"):
            invoke("packet", *identity)


@pytest.mark.level("integration")
def test_bound_improvement_prepares_and_replays_checkout_input(tmp_path: Path) -> None:
    from factory.database.provider import current_database
    from factory.processes import improvement_child
    from factory.review.local_snapshot import saved_blob
    from factory.runtime.retro.models import FindingDecision
    from tests.factory.runtime.retro.test_registry import (
        VARIANT,
        assignment,
        observation,
        report,
        source,
    )

    repo = tmp_path / "checkout"
    repo.mkdir()
    checkout(repo)
    approved = repo / "candidate.txt"
    approved.write_text("approved preimage")
    selected = attach_project(make_installation(tmp_path / "installation"), repo)
    run_id = "fixture-parent"
    with use_project_store(selected):
        registry = current_database().retro
        retro = report("fixture-retro", observation("episode", "lost-prepare"))
        [observed] = registry.import_report(
            repo, assignment(retro, source("episode")), retro
        ).observations
        registry.record_decision(
            repo,
            VARIANT,
            observed.finding_id,
            observed.revision,
            FindingDecision(
                request_id="fixture-choice",
                run_id=run_id,
                decision="selected",
                reason="Confirm original symptom",
                observation_ids=(observed.observation_id,),
            ),
        )
        run = ProcessRun(
            run_id=run_id,
            process="self-improvement",
            definitions={},
            handlers={},
            revision=0,
            subject={
                "variant": VARIANT,
                "intake": {"repository": str(repo), "allowed_paths": [approved.name]},
            },
            state=ProcessState(
                phase="child",
                facts={
                    "selection": {
                        "selected": {
                            "route": "selected",
                            "finding_id": observed.finding_id,
                            "problem": "Lost result",
                            "success": "Result restored",
                            "control": "Neighbor passes",
                        }
                    },
                    "preselection": {
                        "choices": {observed.finding_id: {"evidence": "fixture observation"}}
                    },
                },
            ),
        )
        payload = {
            "action": "prepare",
            "files": [approved.name],
            "case_check": "case",
            "control_check": "control",
            "verification": "command",
        }
        assert not (repo / ".factory").exists()
        # Simulate loss after the source write and before persisting the child fact.
        prepared = improvement_child.advance(repo, run.model_copy(deep=True), payload)
        task = repo / prepared["child"]["task"]
        content = task.read_bytes()
        inode = task.stat().st_ino
        assert improvement_child.advance(repo, run.model_copy(deep=True), payload) == prepared
        assert task.read_bytes() == content and task.stat().st_ino == inode
        assert digest(content) == prepared["child"]["source_sha256"]
        blob = task.parent.relative_to(repo) / "blobs" / digest(approved.read_bytes())
        assert not (repo / blob).exists()
        assert storage_file(repo, blob.as_posix()).read_bytes() == approved.read_bytes()
        start = improvement_child._comparison(prepared["child"])
        assert saved_blob(repo, start, approved.name).content == approved.read_bytes()
        persisted = registry.show(repo, VARIANT, observed.finding_id)
        assert persisted is not None and len(persisted.attempts) == 1
        task.write_text("changed source")
        with pytest.raises(Invalid, match="Previously persisted child source differs"):
            improvement_child.advance(repo, run.model_copy(deep=True), payload)
        assert task.read_text() == "changed source"
