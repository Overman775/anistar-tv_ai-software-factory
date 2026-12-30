"""Exercise the controller's Teacher queue and checkout-owned publication."""

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from factory.database.provider import current_database
from factory.database.sqlite.adapter import use_project_store, workflow_database_path
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import settings, use_environment
from factory.git_environment import checkout_environment
from factory.isolated_runs.binding import CONTROL
from factory.isolated_runs.contracts import Base, Result
from factory.isolated_runs.history import accept_result, ready_result
from factory.isolated_runs.project import git as git_text
from factory.locations import Installation, attach_project, bind_runtime, copy_grant
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import use_project_locations
from factory.runtime import lessons, teacher
from factory.runtime.graph_inputs import propose_lesson
from factory.runtime.knowledge.cli import installed_controller
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests.factory.cli_invocation import invoke_cli
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.runtime.test_artifact_roots import (
    approve_local_project,
    init_bound_verification,
    start_bound_author,
)
from tests.factory.runtime.test_project_store import checkout, local_closure_fixture
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git, make_installation


def exercise_owned_proposal(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    after_publish: Callable[..., None] | None = None,
    supplied_installation: Installation | None = None,
    after_closed: Callable[..., None] | None = None,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    root = fixture.root
    checkout(root)
    other = tmp_path / "other"
    other.mkdir()
    checkout(other)
    installation = supplied_installation or LocalShell(tmp_path / "factory", tmp_path).home
    controller = attach_project(installation, root)
    monkeypatch.setattr("factory.isolated_runs.history.load_config", lambda _: fixture.config)
    monkeypatch.setattr(
        "factory.isolated_runs.history.control_config_path",
        lambda *_: Path(fixture.config["_path"]),
    )
    attach_project(installation, other)
    private_path = root / ".factory/local-owner.md"
    private_path.parent.mkdir(exist_ok=True)
    private_path.write_text("A private project preference")
    (root / ".git/info/exclude").write_text(".factory/local-owner.md\n")
    private_profile = (
        "id: owned-a\nfactory: current\nrules:\n  worker:\n"
        "  - id: private-owner\n    file: local-owner.md\n"
        "    for: {processes: [implement], roles: [implementer, teacher]}\n"
    )
    (root / ".factory/project.yaml").write_text("id: owned-a\nfactory: current\n")
    (other / ".factory").mkdir(exist_ok=True)
    (other / ".factory/project.yaml").write_text("id: owned-b\nfactory: current\n")
    git(root, "add", ".factory/project.yaml", "AGENTS.md", "lib", "fixture-project.yaml")
    git(root, "commit", "-qm", "Configure the integration fixture")
    approve_local_project(controller)
    git(other, "add", ".factory/project.yaml")
    git(other, "commit", "-qm", "Configure other project")
    first_run = "run-111111111111"
    base = git_text(root, "rev-parse", "HEAD")
    first_runtime = bind_runtime(controller, root, first_run)
    _, first_owner, first_directory = init_bound_verification(
        fixture, controller, first_runtime, source_branch="main"
    )
    assert first_owner.copy_grant is not None
    registry = Registry(root)
    with (
        use_project_store(first_runtime),
        use_project_locations(first_runtime),
        use_environment({**settings(), CONTROL: str(first_directory)}),
    ):
        start_bound_author(fixture, first_run, first_directory)
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        assert fixture.verify()["outcome"] == "PASS"
        fixture.ledger.accept("accept-label")
        ref = fixture.ledger.read()["nodes"]["write-label"]["report_ref"]
        git(root, "add", "-u")
        git(root, "commit", "--allow-empty", "-qm", "Accept the first test workflow")
        first_sha = git_text(root, "rev-parse", "HEAD")
        lifecycle_graph.archive(
            fixture.ledger, "completed", "Fixture verified", None, accepted_sha=first_sha
        )
        archive = workflow_database_path(root)
    with use_project_store(controller), use_project_locations(controller):
        owner = registry.change(
            first_run,
            lambda row: row.model_copy(
                update={
                    "stage": "archive",
                    "base": Base(commit=base, branch="main"),
                    "prepared_at": 1.0,
                    "journal": "workflow.sqlite3",
                    "result": Result(
                        outcome="completed", reason="Fixture verified", accepted_sha=first_sha
                    ),
                }
            ),
        )
        first_receipt = accept_result(
            root, owner, local_closure_fixture(root, root, archive, owner), None, root
        )
        assert ready_result(root, first_run) == first_receipt
        assert registry.finalize(first_run).finished_at is not None
        [first_event] = teacher.pending(root)
    shutil.move(archive.parent, tmp_path / "source-archive")
    linked = tmp_path / "temporary-checkout"
    git(root, "worktree", "add", "-qb", "analysis-input", str(linked))
    runtime = bind_runtime(controller, linked, "run-0123456789ab")
    fixture.root, fixture.ledger = linked, Ledger(linked)
    run, admitted, directory = init_bound_verification(
        fixture, controller, runtime, source_branch="main"
    )
    assert admitted.copy_grant is not None
    with (
        use_project_store(runtime),
        use_project_locations(runtime),
        use_environment({**settings(), CONTROL: str(directory)}),
    ):
        start_bound_author(fixture, run, directory)
        application = {"report_ref": ref, "result": "Verified this technique on the second task"}
        fixture.ledger.finish(
            "write-label", fixture.report("write-label", applied_cases=[application])
        )
        assert fixture.verify()["outcome"] == "PASS"
        fixture.ledger.accept("accept-label")
    with (
        use_project_store(runtime),
        use_project_locations(runtime),
        use_environment({**settings(), CONTROL: str(directory)}),
    ):
        git(linked, "commit", "--allow-empty", "-qm", "Accept the private fixture")
        accepted_sha = git_text(linked, "rev-parse", "HEAD")
        lifecycle_graph.archive(
            fixture.ledger, "completed", "Fixture verified", None, accepted_sha=accepted_sha
        )
        with pytest.raises(Invalid, match="Control owns cleanup for a managed run"):
            fixture.ledger.clean()
        archived_db = workflow_database_path(linked)
    with use_project_store(controller), use_project_locations(controller):
        registry = Registry(root)
        owner = registry.change(
            run,
            lambda row: row.model_copy(
                update={
                    "stage": "archive",
                    "base": Base(commit=first_sha, branch="main"),
                    "prepared_at": 1.0,
                    "journal": "workflow.sqlite3",
                    "result": Result(
                        outcome="completed", reason="Fixture verified", accepted_sha=accepted_sha
                    ),
                }
            ),
        )
        accepted = accept_result(
            root, owner, local_closure_fixture(root, linked, archived_db, owner), None, linked
        )
        assert ready_result(root, run) == accepted
        finished = registry.finalize(run)
        assert finished.finished_at is not None and finished.result_id == accepted.result_id
        [event] = [key for key in teacher.pending(root) if key != first_event]
    git(root, "worktree", "remove", str(linked))
    assert not linked.exists()
    (root / ".factory/project.yaml").write_text(private_profile)
    git(root, "add", ".factory/project.yaml")
    git(root, "commit", "-qm", "Select private instruction in this clone")
    with use_project_store(controller), use_project_locations(controller):
        assert ready_result(root, run) == accepted
    if supplied_installation is not None:
        # This fixture manually creates a run binding rather than running the
        # host cleanup. The verified archive has already been imported above.
        shutil.rmtree(runtime.state_home)
    create = lessons.Lesson(
        id="cobalt-lesson",
        scope="project",
        title="Test isolated publication",
        applies_when="When the indicator drifts",
        observed="The indicator settled",
        action="Read the cobalt indicator after it settles",
        tags=["cobalt"],
    )

    def cli(at: Path, *args: str, error: str | None = None) -> Any:
        with installed_controller(installation, at):
            result = invoke_cli(["lessons", *args], cwd=at)
        if error:
            assert result.returncode != 0 and error in result.stderr, result
            return None
        assert result.returncode == 0, result
        return json.loads(result.stdout)

    def public(at: Path, *args: str, error: str | None = None) -> Any:
        result = subprocess.run(
            [
                sys.executable,
                "-E",
                "-s",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[1]); from factory.cli import main; "
                "sys.exit(main(sys.argv[3:], installation_home=Path(sys.argv[2])))",
                str(installation.engine),
                str(installation.home.directory),
                "lessons",
                "--workspace",
                str(at),
                *args,
                "--json",
            ],
            cwd=at,
            env=checkout_environment(),
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
        assert result.returncode == (1 if error else 0), result
        payload = json.loads(result.stdout)
        if error:
            assert payload["ok"] is False and error in result.stdout, result
        return payload

    with installed_controller(installation, root):
        assert teacher.owner_instructions(root) == private_path.read_text()
    with installed_controller(installation, other):
        assert teacher.owner_instructions(other) == ""
        other_profile = other / ".factory/project.yaml"
        original_profile = other_profile.read_text()
        other_profile.write_text((root / ".factory/project.yaml").read_text())
        with pytest.raises((FileNotFoundError, ValueError), match="local-owner"):
            teacher.owner_instructions(other)
        other_profile.write_text(original_profile)
    assert private_path.read_text() == "A private project preference"
    first = cli(root, "teacher-launch", first_event)["dispatch_id"]
    cli(root, "teacher-launch", first_event, "--bind", first, "first-analysis")
    cli(root, "complete", first_event, "--dispatch", first, error="why no lesson")
    cli(root, "complete", first_event, "--dispatch", first, "--reason", "No reusable change")
    assert cli(root, "route", first_event)["resolution"] == "No reusable change"
    with installed_controller(installation, root):
        document = propose_lesson(root, create)
        replacement = propose_lesson(root, create.model_copy(update={"action": "Other action"}))
        private_document = propose_lesson(
            root,
            create.model_copy(
                update={
                    "id": "private-lesson",
                    "observed": f"Found at {linked}/fixture-private.txt",
                }
            ),
        )
        original = teacher.read_event(root, event)
        assert original.incidents
        [incident] = original.incidents
        assert original.incidents[incident].applied_cases == [application]
        assert not lessons.search_lessons(root, "cobalt")
    dispatch = cli(root, "teacher-launch", event)["dispatch_id"]
    cli(root, "teacher-launch", event, "--bind", dispatch, "analysis-attempt")
    privacy_error = "Remove private evidence"
    cli(root, "propose", event, private_document, "--dispatch", dispatch, error=privacy_error)
    with installed_controller(installation, root):
        assert not teacher.read_event(root, event).proposals
        assert not (root / ".factory/lessons").exists()
    # Simulate a proposal persisted by the previous candidate before the repair.
    with monkeypatch.context() as earlier_capture:
        earlier_capture.setattr(teacher, "_check_public_card", lambda *args, **kwargs: None)
        cli(root, "propose", event, private_document, "--dispatch", dispatch)
    cli(root, "publish", event, document, "--dispatch", dispatch, error="proposal capture")
    cli(
        root,
        "propose",
        event,
        document,
        "--dispatch",
        dispatch,
        "--incident",
        "other",
        error="Select a verified incident",
    )
    cli(
        root,
        "propose",
        event,
        document,
        "--dispatch",
        dispatch,
        "--revision",
        "0" * 64,
        error="Lesson changed",
    )
    result = cli(root, "propose", event, document, "--dispatch", dispatch)
    assert result == cli(root, "propose", event, document, "--dispatch", dispatch)
    assert (result["document"], result["incident"]) == (document, incident)
    cli(root, "complete", event, "--dispatch", dispatch)
    assert cli(root, "search", "cobalt") == []
    assert not (root / ".factory/lessons").exists()
    assert not (root / ".factory/memory").exists()
    git(root, "diff", "--exit-code")
    with installed_controller(installation, root):
        stored = teacher.read_event(root, event)
        assert stored.key() == original.key() == event and stored.done
        assert {proposal.document for proposal in stored.proposals} == {document, private_document}
        assert not teacher.pending(root)
    if after_closed is not None:
        after_closed(root, installation, cli, public, event, document, incident)
    # A completed origin is inert after an engine update, including at owner approval.
    real = teacher.handler_hashes
    with monkeypatch.context() as update:
        update.setattr(
            teacher, "handler_hashes", lambda: real() | {"runtime/teacher.py": "updated"}
        )
        routed = cli(root, "route", event)
        assert any(row["lesson"]["id"] == create.id for row in routed["proposals"])
        cli(root, "teacher-launch", event, error="Restore the registered Teacher handlers")
    assert public(root, "route", event)["done"] is True
    public(other, "route", event, error="Teacher event not found")
    unattached = tmp_path / "unattached"
    unattached.mkdir()
    checkout(unattached)
    public(unattached, "route", event, error="Lessons require an attached project checkout")
    assert not (unattached / ".factory").exists()
    approval = (incident, "private owner request", "Approve the exact card", "--capture")
    cli(root, "user", *approval, "--proposal", event, "0" * 64, error="Select a proposal")
    cli(
        root,
        "user",
        "wrong",
        *approval[1:],
        "--proposal",
        event,
        document,
        error="Approval incident mismatch",
    )
    with installed_controller(installation, root):
        config = fixture.config
        monkeypatch.setattr(
            "factory.runtime.scheduling.teacher_dispatch.load_process_config",
            lambda *_: config,
        )
    cli(root, "user", *approval, "--proposal", event, private_document, error=privacy_error)
    with monkeypatch.context() as earlier_approval:
        earlier_approval.setattr(teacher, "_check_public_card", lambda *args, **kwargs: None)
        staged = cli(root, "user", *approval, "--proposal", event, private_document)
    old_publisher = cli(root, "teacher-launch", staged)["dispatch_id"]
    cli(root, "teacher-launch", staged, "--bind", old_publisher, "staged-publish-attempt")
    for _ in range(2):
        cli(
            root,
            "publish",
            staged,
            private_document,
            "--dispatch",
            old_publisher,
            error=privacy_error,
        )
    with installed_controller(installation, root):
        assert not teacher.read_event(root, staged).changes
        assert not (root / ".factory/lessons").exists()
    if supplied_installation is not None:
        cli(
            root,
            "complete",
            staged,
            "--dispatch",
            old_publisher,
            "--reason",
            "Rejected private card",
        )
    publish = public(root, "user", *approval, "--proposal", event, document)
    assert publish != event
    fresh = cli(root, "teacher-launch", publish)["dispatch_id"]
    assert fresh != dispatch
    cli(root, "teacher-launch", publish, "--bind", fresh, "publish-attempt")
    cli(root, "publish", publish, document, "--dispatch", dispatch, error="bound dispatch")
    cli(
        root,
        "publish",
        publish,
        replacement,
        "--dispatch",
        fresh,
        error="approved proposal or base revision",
    )
    competing = attach_project(make_installation(tmp_path / "other-factory"), root)
    reserved = copy_grant(competing, competing.workspace, "run-ffffffffffff")
    assert reserved.acquire()
    public(
        root, "publish", publish, document, "--dispatch", fresh, error="Physical checkout is in use"
    )
    assert not (root / ".factory/lessons").exists()
    reserved.release()
    cli(
        root,
        "publish",
        publish,
        document,
        "--dispatch",
        fresh,
        "--revision",
        "0" * 64,
        error="approved proposal or base revision",
    )
    update_event = teacher.update_event

    def interrupted(*args: Any, **kwargs: Any) -> None:
        changed = args[2]
        if changed.changes and changed.changes[0].confirmed:
            raise ValueError("simulated failure after card write")
        update_event(*args, **kwargs)

    with monkeypatch.context() as interrupted_write:
        interrupted_write.setattr(teacher, "update_event", interrupted)
        cli(root, "publish", publish, document, "--dispatch", fresh, error="after card write")
    path = root / ".factory/lessons/cobalt-lesson.md"
    physical = path.stat()
    public(other, "publish", publish, document, "--dispatch", fresh, error="Unknown graph input")
    published = public(root, "publish", publish, document, "--dispatch", fresh)
    assert published == public(root, "publish", publish, document, "--dispatch", fresh)
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (physical.st_ino, physical.st_mtime_ns)
    cli(root, "complete", publish, "--dispatch", fresh)
    with installed_controller(installation, root):
        assert len(teacher.read_event(root, publish).changes) == 1
        assert current_database().runs.read_input(root, "lesson", document)
    shared = path.read_text()
    for private in (
        first_run,
        run,
        dispatch,
        fresh,
        event,
        str(root),
        str(linked),
        private_path.read_text(),
    ):
        assert private not in shared
    assert "publication:" in shared
    assert cli(root, "search", "cobalt")[0]["id"] == create.id
    assert cli(other, "search", "cobalt") == []
    git(root, "add", str(path.relative_to(root)))
    git(root, "commit", "-qm", "Share approved card")
    git(other, "fetch", str(root), "HEAD")
    git(other, "restore", "--source", "FETCH_HEAD", str(path.relative_to(root)))
    assert public(other, "search", "cobalt")[0]["id"] == create.id
    if after_publish is not None:
        after_publish(root, other, path, installation, cli, public, event, document, incident)


@pytest.mark.level("integration")
def test_owned_proposal_survives_cleanup_and_has_new_publication_dispatch(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercise_owned_proposal(tmp_path, request, monkeypatch)


@pytest.mark.level("integration")
def test_installed_deletion_uses_only_the_project_catalog(tmp_path: Path) -> None:
    from tests.factory.runtime.knowledge.test_catalog_roots import card

    root = tmp_path / "project"
    root.mkdir()
    checkout(root)
    installation = make_installation(tmp_path / "factory")
    attach_project(installation, root)
    shutil.copytree(FACTORY_ROOT / "graphs", installation.method / "graphs")
    private = card(root / ".factory/lessons", "project", "target", "Current project card")
    legacy = card(
        root / ".factory/memory/lessons/project", "project", "target", "Legacy project card"
    )
    common = card(installation.method / "lessons", "factory", "common", "Method card")
    with installed_controller(installation, root):
        with pytest.raises(Invalid, match="method lessons are read-only"):
            teacher.enqueue(
                root,
                teacher.TeacherJob(
                    kind="user", incident="owner", source="msg", delete_target="common"
                ),
            )
        key = teacher.enqueue(
            root,
            teacher.TeacherJob(kind="user", incident="owner", source="msg", delete_target="target"),
        )
        [entry] = lessons.lookup(root, "target")
        competing = attach_project(make_installation(tmp_path / "other-factory"), root)
        reserved = copy_grant(competing, competing.workspace, "run-ffffffffffff")
        assert reserved.acquire()
        revision = private.read_bytes()
        with pytest.raises(Invalid, match="Physical checkout is in use"):
            teacher.delete(root, key, entry.revision)
        assert private.read_bytes() == revision
        reserved.release()
        teacher.delete(root, key, entry.revision)
        assert not private.exists()
        receipt = private.parent / f".{key}.removed"
        assert receipt.is_file() and not lessons.lookup(root, "target")
        teacher.delete(root, key, entry.revision)
        teacher.complete(root, key)
        assert not receipt.exists()
        assert len(teacher.read_event(root, key).changes) == 1
    assert "Legacy project card" in legacy.read_text()
    assert "Method card" in common.read_text()
