"""Drive automatic Teacher delivery against a sealed synthetic Worktree."""

import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
import yaml

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.provider import current_database
from factory.database.sqlite import isolated_run_history, sqlite_export_feed, workflow_db
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.sqlite_history_repository import Inventory
from factory.environment import settings, use_environment
from factory.git_environment import checkout_environment
from factory.isolated_runs import host, macos_worker
from factory.isolated_runs.archive_files import ResultReceipt
from factory.isolated_runs.binding import CONTROL, Binding, read_binding
from factory.isolated_runs.contracts import Base, CollectionGrant, Request, Result, Run
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.history import accept_result, ready_result
from factory.locations import attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import use_project_locations
from factory.runtime import command_worker, lessons, teacher
from factory.runtime.contracts import ExecutionReceipt, State
from factory.runtime.knowledge.case_search import search_cases
from factory.runtime.knowledge.teacher_job_repository import TeacherJobRepository
from factory.runtime.observability.export_feed import SearchObservation, TeacherObservation
from factory.runtime.scheduling import lifecycle_graph, teacher_dispatch
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import METHOD_CONFIG, load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests import python_client
from tests.factory.runtime.knowledge.test_catalog_roots import card
from tests.factory.runtime.test_project_store import checkout, local_closure_fixture
from tests.factory.runtime.workflow_fixture import WorkflowFixture, bound_teacher
from tests.factory.test_locations import git, make_installation

GENERATION = "c" * 64


def git_text(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=root, env=checkout_environment(), text=True
    ).strip()


@pytest.mark.level("integration")
@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS attempt boundary")
@pytest.mark.parametrize("capture_card", [True, False])
def test_capture_survives_release_and_replays_one_process(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    capture_card: bool,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    root = fixture.root
    checkout(root)
    (root / ".git/info/exclude").write_text("/.factory/\n")
    git(root, "add", "lib", "AGENTS.md", "fixture-project.yaml")
    git(root, "commit", "-qm", "Commit test inputs")
    base = git_text(root, "rev-parse", "HEAD")
    installation = make_installation(tmp_path / "factory", package=True)
    controlling = attach_project(installation, root)
    linked = tmp_path / "managed"
    git(root, "worktree", "add", "-qb", "managed", str(linked))
    git(linked, "commit", "--allow-empty", "-qm", "Accepted test output")
    accepted = git_text(linked, "rev-parse", "HEAD")
    fixture.root, fixture.ledger = linked, Ledger(linked)
    # Build the sealed input through the source Runtime. The installed Host
    # under test only owns import, release and the post-archive assignment.
    run_id = "run-111112222233"
    monkeypatch.setattr("factory.isolated_runs.history.load_config", lambda _: fixture.config)
    task = Request(key="automatic-capture", mode="worktree", task="fixture")
    graph = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    result = Result(outcome="completed", reason="Fixture verified", accepted_sha=accepted)
    run = Run(
        id=run_id,
        request=task,
        definition=graph,
        definition_sha256=digest(graph.encode()),
        config_path=METHOD_CONFIG,
        mode="worktree",
        stage="archive",
        created_at=1,
        prepared_at=1,
        reserved=True,
        profile_id=fixture.config["_project"]["data"]["id"],
        collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
        resource_id=str(linked),
        journal=run_id,
        result=result,
        source_branch="main",
        base=Base(commit=base, branch="main"),
    )
    with use_project_store(controlling), use_project_locations(controlling):
        controller = host.Host(root)
        controller.registry.submit(task, run.config_path, lambda: run)
        environment = Environment(root, run)
        runtime = bind_runtime(controlling, linked, run_id)
    environment.directory.mkdir(parents=True, exist_ok=True)
    atomic_json(
        environment.directory / "start.json",
        Binding(
            run_id=run_id,
            workspace=str(linked),
            config_path=fixture.config["_path"],
            task="fixture",
            mode="worktree",
            source_branch="main",
            profile_id=run.profile_id,
            collection=run.collection,
        ).model_dump(mode="json"),
    )
    prepare_event = teacher.run_review_event

    def pin_generation(state: State) -> teacher.TeacherJob:
        binding = read_binding(environment.directory).model_copy(
            update={"local_generation": GENERATION}
        )
        unconfigured = state.copy()
        unconfigured["config"] = state["config"].copy()
        unconfigured["config"]["_defaults"] = {
            role: name for role, name in state["config"]["_defaults"].items() if role != "teacher"
        }
        with patch("factory.isolated_runs.binding.read_binding", return_value=binding):
            skipped = prepare_event(unconfigured)
            assert skipped.done and skipped.profile is None and not skipped.attempts
            return prepare_event(state)

    with (
        use_environment({**settings(), CONTROL: str(environment.directory)}),
        patch("factory.runtime.workflow.managed_worker_admission", return_value=False),
        patch.object(teacher, "run_review_event", pin_generation),
    ):
        assert fixture.init()["run_id"] == run_id
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        checked = fixture.verify()
        assert checked["outcome"] == "PASS", checked
        fixture.ledger.accept("accept-label")
        lifecycle_graph.archive(
            fixture.ledger, "completed", result.reason, None, accepted_sha=accepted
        )
        source = workflow_db.database_path(linked)
    with use_project_store(runtime):
        relocated = workflow_db.database_path(linked)
        relocated.parent.mkdir(mode=0o700, exist_ok=True)
        shutil.move(source, relocated)
        source = relocated
    with (
        use_project_store(controlling),
        use_project_locations(controlling),
        patch("factory.isolated_runs.history.load_config", return_value=fixture.config),
    ):
        assert teacher.pending(root) == []
        accepted_receipt = accept_result(
            root, run, local_closure_fixture(root, linked, source, run), environment, linked
        )
        [key] = teacher.pending(root)
        queued = controller.registry.get(run_id)
        assert controller._ready_teacher([queued]) is None
        released = controller.registry.finalize(run_id)
        assert not released.reserved
        assert ready_result(root, run_id, result_id=released.result_id) == accepted_receipt
        with pytest.raises(Invalid, match="verified accepted result"):
            ready_result(root, run_id, result_id=released.result_id, teacher_event_id="a" * 64)
    git(root, "worktree", "remove", str(linked))
    assert not linked.exists()
    before_git = git_text(root, "status", "--porcelain")

    launches = tmp_path / "launches"
    resume = tmp_path / "resume"
    binary = tmp_path / "codex"
    binary.write_text(
        python_client(
            "import json, sys, time\n"
            "prompt = json.loads(sys.stdin.read().split('\\n', 1)[1])\n"
            "assert any(entry['lesson']['id'] == 'added-between-wakes' for entry in prompt['catalog'])\n"
            f"with open({str(launches)!r}, 'a') as output: output.write('started\\n')\n"
            "print(json.dumps({'type':'thread.started','thread_id':'synthetic-thread'}))\n"
            "print(json.dumps({'type':'turn.started'}))\n"
            "reply = {'reason':'Fixture review complete'}\n"
            + (
                "reply.update(incident=prompt['accepted_cases'][0]['incident'], lesson={"
                "'id':'cobalt-lesson','scope':'project','title':'Camera drift',"
                "'applies_when':'Indicator drifts','observed':'It settled',"
                "'action':'Read the settled indicator','tags':['cobalt']})\n"
                if capture_card
                else ""
            )
            + f"from pathlib import Path\nready = Path({str(resume)!r})\n"
            "deadline = time.monotonic() + 5\n"
            "while not ready.exists():\n"
            "    assert time.monotonic() < deadline, 'bind barrier not reached'\n"
            "    time.sleep(0.01)\n"
            "print(json.dumps({'type':'item.completed','item':"
            "{'type':'agent_message','text':json.dumps(reply)}}))\n"
            "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10}}))\n"
        )
    )
    binary.chmod(0o700)
    monkeypatch.setattr(host, "launch_generation", lambda _: GENERATION)
    monkeypatch.setattr(host, "require_installed_interpreter", lambda _: None)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(teacher_dispatch, "load_process_config", lambda _: fixture.config)
    monkeypatch.setattr(macos_worker, "codex_executable", lambda **_: str(binary))
    monkeypatch.setattr(macos_worker, "check_codex_login", lambda *_, **__: None)
    monkeypatch.setattr(host, "_host_command", lambda _: (["test-controlled-host"], None))
    started = []

    def normal_wake() -> None:
        host.wake(root, start=lambda *_, **__: started.append("wake"))
        host.serve(root)

    with use_project_store(controlling), use_project_locations(controlling):
        with patch.object(
            macos_worker, "check_codex_login", side_effect=ValueError("Fixture login unavailable")
        ):
            normal_wake()
        blocked = teacher.route(root, key)
        assert blocked["automatic_block"] == "Fixture login unavailable"
        assert not launches.exists()
        unconfigured = fixture.config.copy()
        unconfigured["_defaults"] = {
            role: name for role, name in fixture.config["_defaults"].items() if role != "teacher"
        }
        with patch.object(
            teacher_dispatch, "load_process_config", return_value=unconfigured
        ) as load:
            normal_wake()
            load.assert_called_once_with(root)
        blocked = teacher.route(root, key)
        assert "Restore the archived Teacher profile" in str(blocked["automatic_block"])
        assert not teacher.read_event(root, key).attempts and not launches.exists()
        git(root, "switch", "-qc", "other")
        normal_wake()
        assert not launches.exists()
        git(root, "switch", "-q", "main")
        with patch.object(
            macos_worker, "teacher_capture", side_effect=RuntimeError("interrupt claim")
        ):
            with pytest.raises(RuntimeError, match="interrupt claim"):
                normal_wake()
        assert not launches.exists()
        [reserved] = teacher.read_event(root, key).attempts
        assert reserved.status == "reserved" and reserved.handle is None
        reserve_request = macos_worker._atomic_json

        def interrupt_request(path: Path, value: object, *, create_only: bool = False) -> None:
            if path.name == "request.json" and path.parent.name == reserved.dispatch_id:
                raise RuntimeError("interrupt request publication")
            reserve_request(path, value, create_only=create_only)

        with patch.object(macos_worker, "_atomic_json", side_effect=interrupt_request):
            with pytest.raises(RuntimeError, match="interrupt request publication"):
                normal_wake()
        assert not launches.exists()
        assert teacher.read_event(root, key).attempts == [reserved]
        saved = lessons.lesson_file(root, "project", "added-between-wakes")
        card(saved.parent, "project", "added-between-wakes", "Check the updated fixture")
        git(root, "add", "-f", str(saved))
        git(root, "commit", "-qm", "Update catalog after interrupted preparation")
        deliver = teacher_dispatch.deliver

        def lost_handle(
            workspace: Path,
            event: str,
            requested: str | None,
            bind: list[str] | None,
            stopped: list[str] | None,
            jobs: TeacherJobRepository,
            *,
            automatic: bool = False,
        ) -> dict[str, object]:
            if bind is not None:
                resume.touch()
                raise RuntimeError("interrupt bind")
            return deliver(workspace, event, requested, bind, stopped, jobs, automatic=automatic)

        with patch.object(teacher_dispatch, "deliver", side_effect=lost_handle):
            with pytest.raises(RuntimeError, match="interrupt bind"):
                normal_wake()
        assert launches.read_text().splitlines() == ["started"]
        assert teacher.read_event(root, key).attempts == [reserved]
        with patch.object(teacher, "complete", side_effect=RuntimeError("interrupt completion")):
            with pytest.raises(RuntimeError, match="interrupt completion"):
                normal_wake()
        captured = teacher.route(root, key)
        assert not captured["done"]
        proposals = captured["proposals"]
        assert isinstance(proposals, list) and len(proposals) == int(capture_card)
        normal_wake()
        completed = teacher.route(root, key)
        assert completed["done"] and completed["proposals"] == captured["proposals"]
        event = teacher.read_event(root, key)
        [attempt] = event.attempts
        assert attempt.status == "stopped" and attempt.handle and attempt.evidence
        assert accept_result(root, run, None, None, None) == accepted_receipt
        normal_wake()
        assert teacher.route(root, key) == completed
        assert launches.read_text().splitlines() == ["started"]
        assert not lessons.search_lessons(root, "cobalt")
        assert ready_result(root, run_id) == accepted_receipt
        assert git_text(root, "status", "--porcelain") == before_git == ""
    assert started == ["wake"] * 9
    other = tmp_path / "other"
    other.mkdir()
    checkout(other)
    attached = attach_project(installation, other)
    with use_project_store(attached), use_project_locations(attached):
        assert current_database().teacher.pending(other, False, lambda: "refs/heads/main") == []


@pytest.mark.level("integration")
def test_unknown_native_launch_is_not_repeated(tmp_path: Path) -> None:
    invocation = tmp_path / "capture"
    address: dict[str, object] = {"event": "test", "dispatch": "stable-ticket"}
    with patch.object(
        macos_worker, "_spawn_helper", side_effect=OSError("launch interrupted")
    ) as launch:
        with pytest.raises(OSError, match="launch interrupted"):
            macos_worker.teacher_capture(
                invocation, address, b"test", "test", "medium", lambda: "/test", lambda _: None
            )
        assert (
            macos_worker.teacher_capture(
                invocation,
                address,
                b"test",
                "test",
                "medium",
                lambda: "/test",
                lambda _: None,
            )
            is None
        )
        launch.assert_called_once()


@pytest.mark.level("integration")
@pytest.mark.parametrize("same_file", [False, True], ids=["separate", "same-file"])
@pytest.mark.parametrize(
    ("launch", "source_allows", "host_allows", "current_start", "finish_allows", "allowed"),
    [
        (False, True, True, True, True, False),
        (True, True, False, True, True, False),
        (True, True, "revoke", True, True, False),
        (None, True, True, True, True, False),
        (True, False, True, True, True, False),
        (True, True, True, False, True, False),
        (True, True, True, True, False, True),
        (True, True, True, True, True, True),
    ],
    ids=[
        "origin-denied",
        "host-revoked",
        "revoked-before-publication",
        "origin-unknown",
        "source-denied",
        "stale-start",
        "teacher-revoked",
        "allowed",
    ],
)
def test_publish_collection_intersection_and_teacher_completion(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    same_file: bool,
    launch: bool | None,
    source_allows: bool,
    host_allows: bool | Literal["revoke"],
    current_start: bool,
    finish_allows: bool,
    allowed: bool,
) -> None:
    def options(enabled: bool) -> dict[str, bool | str]:
        return {"enabled": enabled, "endpoint": "https://fake-collector.invalid/v1/traces"}

    f = WorkflowFixture(request.addfinalizer)
    workspace = f.root
    checkout(workspace)
    controller = workspace if same_file else tmp_path / "controller"
    if not same_file:
        controller.mkdir()
        checkout(controller)
    base = git_text(controller, "rev-parse", "HEAD")
    if not same_file:
        git(workspace, "fetch", "--no-tags", str(controller), base)
        git(workspace, "reset", "--hard", "FETCH_HEAD")
    git(workspace, "commit", "--allow-empty", "-qm", "Fixture accepted output")
    accepted_sha = git_text(workspace, "rev-parse", "HEAD")
    settings_file = f.config_file(lambda raw: raw.update(telemetry=options(source_allows)))
    f.config = load_config(settings_file)
    monkeypatch.setattr("factory.isolated_runs.history.load_config", lambda _: f.config)
    host_settings = controller / ".factory/factory.yaml"
    host_settings.parent.mkdir(exist_ok=True)
    host_config = yaml.safe_load(settings_file.read_text())
    host_config["telemetry"] = options(host_allows is not False)
    host_settings.write_text(yaml.safe_dump(host_config))
    run_id = "run-0123456789ab"
    graph = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    grant = CollectionGrant(allowed=launch is True, policy_sha256="b" * 64)
    owner = Run(
        id=run_id,
        request=Request(key="managed-consent", task="fixture"),
        profile_id="unit-fixture",
        collection=grant,
        definition=graph,
        definition_sha256=digest(graph.encode()),
        mode="worktree",
        config_path=".factory/factory.yaml",
        source_branch="main",
        created_at=0,
        stage="archive",
        reserved=True,
        prepared_at=1.0,
        journal=workflow_db.DATABASE,
        result=Result(outcome="completed", reason="Fixture accepted", accepted_sha=accepted_sha),
        base=Base(commit=base, branch="main"),
        start_attempt_id="a" * 32,
        resource_id=str(workspace),
    )
    directory = tmp_path / "issued"
    monkeypatch.setattr(
        "factory.runtime.observability.export_policy.development_install", lambda: False
    )

    def launch_check(root: Path, key: str, record: ExecutionReceipt) -> subprocess.Popen[bytes]:
        # The subprocess reads the same synthetic grant rather than the checker's dev setting.
        script = (
            "import sys\n"
            "from unittest.mock import patch\n"
            "from factory.environment import use_environment\n"
            "from factory.runtime.command_worker import main\n"
            "from factory.runtime.observability import export_policy\n"
            "with patch.object(export_policy, 'development_install', return_value=False), "
            "use_environment({'FACTORY_ISOLATED_CONTROL': sys.argv.pop(1)}):\n"
            "    main()\n"
        )
        with command_worker.artifact(root, record, ".supervisor.log").open("ab") as log:
            return subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script, str(directory), str(root), key],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )

    monkeypatch.setattr(command_worker, "launch", launch_check)
    # Drive the real journal, search and Teacher writers with a synthetic worker assignment.
    monkeypatch.setattr("factory.runtime.workflow.managed_worker_admission", lambda *_: False)
    monkeypatch.setattr("factory.runtime.workflow.accepted_commit", lambda *_: accepted_sha)
    monkeypatch.setattr(
        "factory.runtime.scheduling.lifecycle_graph.accepted_commit", lambda *_: accepted_sha
    )
    with use_environment({}):
        registry = Registry(controller)
        registry.submit(owner.request, owner.config_path, lambda: owner)
        if not same_file:
            with use_environment({"OTEL_SDK_DISABLED": "true"}):
                lessons.search_lessons(controller, "Local host search before import")
        scope = WorkerScope(
            address=RunAddress(factory_id=registry.project_id() or "", run_id=run_id),
            resource_id=str(workspace),
            start_attempt_id=("a" if current_start else "c") * 32,
        )
        atomic_json(
            directory / "start.json",
            Binding(
                run_id=run_id,
                workspace=str(workspace),
                task=owner.request.task,
                mode="worktree",
                config_path=str(settings_file),
                source_branch="main",
                profile_id=owner.profile_id,
                collection=grant,
                worker_scope=scope,
            ).model_dump(mode="json"),
        )
        with use_environment({CONTROL: str(directory)}):
            assert f.init()["run_id"] == run_id
            f.start("write-label")
            dispatch = f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
            lessons.search_lessons(
                workspace, "allowed origin search", run_id=run_id, dispatch_id=dispatch
            )
            live = current_database().traces.read_trace(workspace, run_id, 1)
            assert [search.dispatch_id for search in live.searches] == [dispatch]
            f.ledger.finish("write-label", f.report("write-label", evidence="Cobalt intake marker"))
            assert f.verify()["outcome"] == "PASS"
            f.ledger.accept("accept-label")
            lifecycle_graph.archive(
                f.ledger, "completed", "Fixture accepted", None, accepted_sha=accepted_sha
            )
            assert teacher.finalizer(workspace, f.ledger.read()) == {
                "role": "teacher",
                "status": "awaiting_acceptance",
            }
        source = workflow_db.database_path(workspace)
        with workflow_db.database(workspace) as db:
            assert db.execute("SELECT kind FROM telemetry_feed").fetchall() == []
            assert db.execute("SELECT otlp_eligible FROM teacher_jobs").fetchall() == []
            search_id, source_collection = db.execute(
                "SELECT id,source_collection FROM lesson_searches WHERE run_id=?", (run_id,)
            ).fetchone()
            assert source_collection == int(launch is True and source_allows)

        def unpublished() -> None:
            with pytest.raises(LookupError):
                sqlite_export_feed.read_run(controller, run_id, expected_project="unit-fixture")
            assert search_cases(controller, "cobalt intake marker") == ([], [])
            if same_file:
                trace = current_database().traces.read_trace(controller, run_id, 1)
                assert (
                    not trace.searches
                    and not sum(trace.search_counts.values())
                    and not trace.applications
                )
                assert all(
                    s.run_id != run_id
                    for s in current_database().traces.read_trace(controller, None, 1).searches
                )
                assert not current_database().history.census(controller, "unit-fixture").events

        unpublished()
        if same_file:
            # A synthetic eligible row cannot move the local feed past its accepted-history gate.
            with workflow_db.database(controller) as db:
                workflow_db.enqueue_trace(db, "search", search_id)
            assert sqlite_export_feed.checkpoint(controller, "read-gate")[1] == 0
            assert sqlite_export_feed.next_event(controller, 0, 10) is None
            with workflow_db.database(controller) as db:
                db.execute("DELETE FROM telemetry_feed WHERE kind='search' AND ref=?", (search_id,))

        def receive() -> ResultReceipt:
            prepared = local_closure_fixture(controller, workspace, source, registry.get(run_id))
            with patch("factory.isolated_runs.history.load_config", return_value=f.config):
                return accept_result(controller, owner, prepared, None, workspace)

        if not current_start:
            with pytest.raises(Invalid, match="collection differs"):
                receive()
            assert ready_result(controller, run_id) is None
            with workflow_db.database(controller) as db:
                assert db.execute("SELECT count(*) FROM teacher_jobs").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM telemetry_feed").fetchone() == (0,)
            return

        projection = tmp_path / "projection"
        projection.mkdir()
        isolated_run_history.project_journal(projection, source, run_id, "main")
        with workflow_db.database(projection) as db:
            assert db.execute("SELECT count(*) FROM telemetry_feed").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM teacher_jobs").fetchone() == (0,)
            assert db.execute("SELECT accepted_collection FROM runs").fetchone() == (None,)
            assert db.execute("SELECT count(*) FROM closed_runs").fetchone() == (0,)

        accept_collection = isolated_run_history._accept_collection

        def interrupted(
            db: sqlite3.Connection, record: Inventory, run_id: str, permit: bool
        ) -> None:
            accept_collection(db, record, run_id, permit)
            raise Invalid("Interrupt after final import writes")

        with patch.object(isolated_run_history, "_accept_collection", interrupted):
            with pytest.raises(Invalid, match="Interrupt after final import writes"):
                receive()
        unpublished()
        with workflow_db.database(controller) as db:
            assert db.execute("SELECT kind FROM telemetry_feed").fetchall() == []
            assert db.execute("SELECT accepted_collection FROM runs").fetchall() == (
                [(None,)] if same_file else []
            )
            assert db.execute("SELECT otlp_eligible FROM teacher_jobs").fetchall() == []

        owner = Registry(controller).get(run_id)
        if host_allows == "revoke":
            publish = Registry.accept_result

            def revoke_before_publication(registry: Registry, *args: Any, **kwargs: Any) -> str:
                # Git and Review preparation finished. Revoke before the owner takes its lock.
                assert workflow_db.host_collection(controller, owner.config_path)
                host_config["telemetry"] = options(False)
                host_settings.write_text(yaml.safe_dump(host_config))
                return publish(registry, *args, **kwargs)

            monkeypatch.setattr(Registry, "accept_result", revoke_before_publication)
        if allowed and finish_allows and not same_file:
            with closing(sqlite3.connect(source)) as writer:
                assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)

                verified_source = isolated_run_history._verify_source

                def interleave(reader: sqlite3.Connection, run_id: str) -> Inventory:
                    verified = verified_source(reader, run_id)
                    with writer:
                        writer.execute(
                            "UPDATE lesson_searches SET elapsed_ms=elapsed_ms+1 WHERE run_id=?",
                            (run_id,),
                        )
                    return verified

                with patch.object(isolated_run_history, "_verify_source", interleave):
                    held = local_closure_fixture(controller, workspace, source, owner)
                with pytest.raises(Invalid, match="Closed journal digest mismatch"):
                    receive()
                with workflow_db.database(controller) as db:
                    assert db.execute("SELECT count(*) FROM runs").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM teacher_jobs").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM telemetry_feed").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM lesson_searches").fetchone() == (1,)
                with writer:
                    writer.execute(
                        "UPDATE lesson_searches SET elapsed_ms=elapsed_ms-1 WHERE run_id=?",
                        (run_id,),
                    )

                ordinal_query = "SELECT ordinal,path FROM artifacts WHERE run_id=? ORDER BY ordinal"
                originals = writer.execute(ordinal_query, (run_id,)).fetchall()
                (first, first_path), (second, second_path) = originals[:2]
                temporary = originals[-1][0] + 1
                seal = verified_source(writer, run_id).seal

                def swap_ordinals() -> None:
                    with writer:
                        writer.executemany(
                            "UPDATE artifacts SET ordinal=? WHERE run_id=? AND ordinal=?",
                            (
                                (temporary, run_id, first),
                                (first, run_id, second),
                                (second, run_id, temporary),
                            ),
                        )

                def interleave_ordinals(reader: sqlite3.Connection, run_id: str) -> Inventory:
                    pinned = verified_source(reader, run_id)
                    swap_ordinals()
                    assert writer.execute(ordinal_query, (run_id,)).fetchall()[:2] == [
                        (first, second_path),
                        (second, first_path),
                    ]
                    assert verified_source(writer, run_id).seal == pinned.seal
                    return pinned

                with patch.object(isolated_run_history, "_verify_source", interleave_ordinals):
                    held = local_closure_fixture(controller, workspace, source, owner)
                with patch("factory.isolated_runs.history.load_config", return_value=f.config):
                    receipt = accept_result(controller, owner, held, None, workspace)
                assert verified_source(writer, run_id).seal == seal
                with pytest.raises(Invalid, match="different closure evidence"):
                    receive()
                with workflow_db.database(controller) as db:
                    assert db.execute(ordinal_query, (run_id,)).fetchall() == originals
                    assert db.execute("SELECT count(*) FROM teacher_jobs").fetchone() == (1,)
                    assert db.execute("SELECT count(*) FROM telemetry_feed").fetchone() == (2,)
                swap_ordinals()
        receipt = receive()
        # The pending Teacher action needs an actual completion and its own current host policy.
        [job] = teacher.pending(controller)
        [pending] = [
            r
            for r in sqlite_export_feed.read_run(controller, run_id)
            if isinstance(r, TeacherObservation)
        ]
        assert (pending.key, pending.uid, pending.job.done) == (job, "teacher:" + job, False)
        original = current_database().history.archived_state(controller, run_id)
        assert original["final_teacher_event"] == job
        cases, unavailable = search_cases(controller, "cobalt intake marker")
        assert not unavailable
        [case] = cases
        assert case.report_ref == original["nodes"]["write-label"]["report_ref"]
        trace = current_database().traces.read_trace(controller, run_id, 1)
        assert [s.dispatch_id for s in trace.searches] == [dispatch]
        assert sum(trace.search_counts.values()) == 1
        assert [
            e.run_id for e in current_database().history.census(controller, "unit-fixture").events
        ] == [run_id]
        with workflow_db.database(controller) as db:
            assert db.execute("SELECT accepted_collection,otlp_eligible FROM runs").fetchone() == (
                int(allowed),
                int(allowed),
            )
            assert db.execute("SELECT otlp_eligible FROM teacher_jobs").fetchone() == (
                int(allowed),
            )
            expected = [("run",), ("search",)] if allowed else []
            assert db.execute("SELECT kind FROM telemetry_feed ORDER BY seq").fetchall() == expected
            if allowed:
                sequence, ref = db.execute(
                    "SELECT seq,ref FROM telemetry_feed WHERE kind='search'"
                ).fetchone()
        if allowed:
            event = sqlite_export_feed.next_event(controller, sequence - 1, sequence)
            assert event is not None and isinstance(event.observation, SearchObservation)
            search = event.observation.search
            assert (search.id, search.run_id, search.dispatch_id) == (int(ref), run_id, dispatch)
            assert (search.id == search_id) is same_file
            assert "source_collection" not in search.model_dump()
        host_config["telemetry"] = options(finish_allows)
        host_settings.write_text(yaml.safe_dump(host_config))

    with use_environment({}):
        with patch.object(
            workflow_db, "host_collection", side_effect=AssertionError("Replay sampled consent")
        ):
            assert accept_result(controller, owner, None, None, None) == receipt
        ticket = bound_teacher(controller, job)
        teacher.complete(controller, job, dispatch_id=ticket)
        [finished] = [
            r
            for r in sqlite_export_feed.read_run(controller, run_id)
            if isinstance(r, TeacherObservation)
        ]
        assert (finished.uid, finished.key, finished.job.done) == (pending.uid, job, True)
        assert current_database().history.archived_state(controller, run_id) == original
        host_config["telemetry"] = options(True)
        host_settings.write_text(yaml.safe_dump(host_config))
        assert accept_result(controller, owner, None, None, None) == receipt
        teacher.complete(controller, job, dispatch_id=ticket)
        with workflow_db.database(controller) as db:
            assert db.execute("SELECT accepted_collection,otlp_eligible FROM runs").fetchone() == (
                int(allowed),
                int(allowed),
            )
            if allowed and finish_allows:
                expected.append(("teacher",))
            assert db.execute("SELECT kind FROM telemetry_feed ORDER BY seq").fetchall() == expected
            assert db.execute("SELECT done,otlp_eligible FROM teacher_jobs").fetchall() == [
                (1, int(allowed and finish_allows))
            ]
