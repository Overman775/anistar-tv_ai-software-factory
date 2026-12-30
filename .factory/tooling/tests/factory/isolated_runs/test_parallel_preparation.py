"""Exercise preparation interruptions in the installed Worktree receiver."""

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs import task_result
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.history import ready_result
from factory.isolated_runs.project import git
from factory.isolated_runs.receiver_read import process_started
from factory.isolated_runs.receiver_records import Process
from factory.locations import CheckoutIdentity, resolve_project, resolve_runtime
from factory.project.profile_io import use_project_locations
from factory.runtime.contracts import State
from factory.runtime.workflow import Ledger
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_parallel_tasks import (
    _assert_archive,
    _assert_archive_cli,
    _client,
    _install_receiver_cut,
    _kill,
    _setup,
    _wait_for_worker_question,
    eventually,
)
from tests.factory.isolated_runs.test_public_intake import Intake

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="installed native macOS checkout")


def _install_preparation_cut(shell: LocalShell, fixture: Path, cut: str) -> None:
    """Interrupt the first task after a real Git preparation effect."""
    file = shell.home.engine / "factory/isolated_runs/task_result.py"
    with file.open("a") as source:
        source.write(
            f"""
_original_preparation_git = inputs._git
def _preparation_git(repo, *args, **kwargs):
    data = _original_preparation_git(repo, *args, **kwargs)
    import json, os, signal
    from pathlib import Path
    from factory.locations import physical_checkout
    marker = Path({str(fixture / "preparation-cut")!r})
    if {cut!r} == "after-add" and args[:2] == ("worktree", "add") and "--no-checkout" in args:
        path = Path(args[-2])
    elif {cut!r} == "after-index" and args[:1] == ("read-tree",):
        path = Path(repo.root)
    elif {cut!r} == "after-checkout" and args[:1] == ("checkout-index",):
        path = Path(repo.root)
    else:
        return data
    if not path.name.endswith("-task-" + graph_identity("a-two")[:24]):
        return data
    try:
        stream = marker.open("x")
    except FileExistsError:
        return data
    with stream:
        json.dump({{"pid": os.getpid(), "copy": physical_checkout(path).model_dump(mode="json")}}, stream)
    os.kill(os.getpid(), signal.SIGKILL)

inputs._git = _preparation_git
"""
        )


def _install_task_hold(shell: LocalShell, task_id: str) -> None:
    """Introduce stale bytes after preparation and before the first worker request."""
    file = shell.home.engine / "factory/isolated_runs/task_result.py"
    with file.open("a") as source:
        source.write(
            f"""
_prepare_writer_before_hold = prepare_writer
def prepare_writer(directory, root, run, state, node, dispatch):
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.project import git
    task = node["task"]
    new = task == {task_id!r} and task not in read_progress(directory, run).copies
    result = _prepare_writer_before_hold(directory, root, run, state, node, dispatch)
    if new:
        path = result.grant.checkout.root.directory
        if task == "d-five":
            git(path, "read-tree", run.base.commit)
            (path / "lib/a-two.txt").write_text("base\\n")
        else:
            (path / "lib/a-two.txt").write_text("retained local edit\\n")
        return _prepare_writer_before_hold(directory, root, Registry(root).get(run.id), state, node, dispatch)
    return result
"""
        )


def _install_recovery_race(shell: LocalShell, fixture: Path) -> None:
    """Let Host commit the clean exit after the public command reads its checkpoint."""
    gate = str(fixture / "recover-snapshot-read")
    file = shell.home.engine / "factory/isolated_runs/host.py"
    with file.open("a") as source:
        source.write(
            f"""
_hold_after_snapshot = Host.hold_exited
def _hold_exited_after_snapshot(self, run, observation):
    gate = Path({gate!r})
    if not observation.abrupt_exit and run.operation == "observation":
        gate.with_name("host-saw-clean-exit").touch()
        deadline = time.monotonic() + 40
        while not gate.is_file():
            assert time.monotonic() < deadline, gate
            time.sleep(0.05)
    return _hold_after_snapshot(self, run, observation)
Host.hold_exited = _hold_exited_after_snapshot
"""
        )
    file = shell.home.engine / "factory/isolated_runs/diagnostics.py"
    with file.open("a") as source:
        source.write(
            f"""
_recover_from_snapshot = _recover_frozen_runtime
def _recover_frozen_runtime(root, registry, run, unstarted, *, automatic):
    gate = Path({gate!r})
    if not automatic and not gate.is_file():
        assert run.operation == "observation", run.stage
        gate.touch()
        deadline = time.monotonic() + 20
        while registry.get(run.id).operation != "reconciliation":
            assert time.monotonic() < deadline, gate
            time.sleep(0.05)
        gate.write_text("observation -> reconciliation")
    return _recover_from_snapshot(root, registry, run, unstarted, automatic=automatic)
"""
        )


def _assert_dependency_hold(
    shell: LocalShell,
    owner: Path,
    run_id: str,
    control: Path,
    fixture: Path,
    current: Callable[[], Run],
    read_journal: Callable[[], State],
) -> None:
    eventually(read_journal, lambda state: "d-five" in state.get("escalation_stops", {}))
    eventually((control / "receiver.exited").is_file, bool)
    prepared = task_result.read_progress(control, current()).copies["d-five"]
    private = prepared.grant.checkout.root.directory
    dependency = private / "lib/a-two.txt"
    stale_index = git(private, "write-tree")
    assert stale_index != prepared.issued.tree
    assert dependency.read_text() == "base\n"
    assert not (fixture / "d-five.start").exists()
    exited_receiver = (control / "receiver.pid").read_bytes()

    # In a loaded run Control was still observing 20s after receiver.exited.
    # Reserve the command's 20s race budget for the transition itself.
    try:
        eventually((fixture / "host-saw-clean-exit").is_file, bool)
    except pytest.fail.Exception as exc:
        exc.add_note("Host did not reach the clean exit barrier before recover")
        raise
    shell.invoke(owner, "recover", run_id)
    assert (fixture / "recover-snapshot-read").read_text() == "observation -> reconciliation"
    rejected = eventually(
        read_journal,
        lambda state: any(
            event["event"] == "task_checkout_rejected" and event.get("task") == "d-five"
            for event in state["events"]
        ),
    )
    assert "d-five" in rejected["escalation_stops"]
    assert rejected["nodes"]["work-d-five"]["status"] == "pending"
    assert rejected["nodes"]["work-b-three"]["status"] == "done"
    assert rejected["nodes"]["work-c-four"]["status"] == "done"
    assert not (fixture / "d-five.start").exists()
    assert dependency.read_text() == "base\n" and git(private, "write-tree") == stale_index

    eventually((control / "receiver.pid").read_bytes, lambda record: record != exited_receiver)
    eventually((control / "receiver.exited").is_file, bool)
    eventually(current, lambda run: run.operation == "reconciliation")
    git(private, "read-tree", prepared.issued.tree)
    dependency.write_text("a-two\n")
    shell.invoke(owner, "recover", run_id)
    _assert_archive(shell, owner, run_id, current, fixture)
    assert (fixture / "d-five.start").is_file()
    assert current().task_copy_grants["d-five"] == prepared.grant
    state = read_journal()
    assert "d-five" not in state.get("escalation_stops", {})
    assert state["nodes"]["work-d-five"]["attempt"] == 1
    assert sum(event["event"] == "task_checkout_released" for event in state["events"]) == 1
    _assert_archive_cli(shell, owner, run_id)


@pytest.mark.level("e2e")
@pytest.mark.parametrize(
    "cut",
    [
        "stop-before-finished",
        "after-add",
        "after-index",
        "after-checkout",
        "dependency-hold",
        "live-hold",
    ],
)
@pytest.mark.usefixtures("installed_local_capacity")
def test_installed_worktree_preparation_or_stop(tmp_path: Path, cut: str) -> None:
    fixture = tmp_path.resolve()
    shell = LocalShell(fixture / "home", fixture)
    stopping = cut == "stop-before-finished"
    recovering_live = cut == "live-hold"
    held = cut in {"dependency-hold", "live-hold"}
    if stopping:
        _install_receiver_cut(shell, fixture, "before-finished", suspend=True)
    elif held:
        _install_task_hold(shell, "a-two" if recovering_live else "d-five")
        if not recovering_live:
            _install_recovery_race(shell, fixture)
    else:
        _install_preparation_cut(shell, fixture, cut)
    intake = Intake(shell.home, fixture)
    _setup(intake, slots=3 if recovering_live else 1, conflict=False, conjunction=False)
    _client(shell, fixture, barrier_timeout=90 if recovering_live else 35)
    proposed = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    options = ["--mode", "worktree", "--task", proposed]
    if cut == "after-checkout":
        (intake.root / "extra").write_text("approved private input\n")
        options.extend(("--include", "extra"))
        preview = shell.invoke(intake.root, "preview", *options)
        options.extend(("--snapshot", preview["snapshot"]))
    run_id = shell.invoke(
        intake.root,
        "submit",
        "--accept-local-commit",
        "--key",
        cut,
        *options,
    )["id"]
    registry = Registry(intake.root)
    control = selected.control_state / "memory" / "isolated-runs" / run_id / "receiver"
    pid = int(shell.host_pid.read_text())
    started = process_started(pid)
    assert started is not None
    host = Process(pid=pid, started=started)

    def current() -> Run:
        with use_project_store(selected):
            return registry.get(run_id)

    def read_journal() -> State:
        run = current()
        assert run.resource_id is not None
        candidate = Path(run.resource_id)
        runtime = resolve_runtime(selected, candidate, run_id)
        with use_project_store(runtime), use_project_locations(runtime):
            return Ledger(candidate).read()

    try:
        run = current()
        assert run.intake is not None
        (fixture / "assignment.json").write_text(
            json.dumps(
                {
                    "run": run_id,
                    "source": run.intake.graph["sources"]["request"]["hash"],
                    "overlap": recovering_live,
                    "conflict": False,
                    "reject": False,
                }
            )
        )
        receiver_before = None
        if recovering_live:
            for task in ("b-three", "c-four"):
                eventually((fixture / f"{task}.barrier").is_file, bool)
            eventually(read_journal, lambda state: "a-two" in state.get("escalation_stops", {}))
            assert not (fixture / "a-two.start").exists()
            private = current().task_copy_grants["a-two"].checkout.root.directory
            copied = private / "lib/a-two.txt"
            assert copied.read_text() == "retained local edit\n"
            copied.write_text("base\n")
            receiver_before = (control / "receiver.pid").read_bytes()
            shell.invoke(intake.root, "recover", run_id)
        question = _wait_for_worker_question(
            shell, intake.root, current, control, fixture, timeout=120
        )
        if recovering_live:
            assert (control / "receiver.pid").read_bytes() == receiver_before
            (fixture / "release-siblings").touch()
        if not stopping and not held:
            witness = json.loads((fixture / "preparation-cut").read_bytes())
            checkout = CheckoutIdentity.model_validate(witness["copy"])
            assert current().task_copy_grants["a-two"].checkout == checkout
            if cut == "after-checkout":
                assert (checkout.root.directory / "extra").read_text() == "approved private input\n"
            process = Process.model_validate_json((control / "receiver.pid").read_bytes())
            assert process.pid != witness["pid"]
        assert question.task_id == "a-two"
        shell.invoke(intake.root, "answer", run_id, question.id, "Proceed")
        if cut == "dependency-hold":
            _assert_dependency_hold(
                shell, intake.root, run_id, control, fixture, current, read_journal
            )
            return
        if not stopping:
            _assert_archive(shell, intake.root, run_id, current, fixture)
            _assert_archive_cli(shell, intake.root, run_id)
            return

        marker = fixture / "receiver-cut"
        eventually(marker.is_file, bool)
        receiver = Process.model_validate_json((control / "receiver.pid").read_bytes())
        assert receiver.pid == int(marker.read_text())
        run = current()
        assert run.resource_id is not None
        candidate = Path(run.resource_id)
        progress = task_result.read_progress(control, run)
        assert progress.pending is not None
        assert (candidate / "lib/a-two.txt").read_text() == "a-two\n"
        shell.invoke(intake.root, "stop", run_id, "Stop the provisional handoff")
        assert current().stop_reason == "Stop the provisional handoff"
        _kill(receiver)
        stopped = eventually(current, lambda item: item.finished_at is not None, timeout=120)
        assert stopped.stop_applied and stopped.result is not None
        assert stopped.result.outcome == "cancelled"
        assert task_result.read_progress(control, stopped).pending is None
        assert (candidate / "lib/a-two.txt").read_text() == "base\n"
        private = stopped.task_copy_grants["a-two"].checkout.root.directory
        assert (private / "lib/a-two.txt").read_text() == "a-two\n"
        assert not (fixture / "d-five.start").exists()
        with use_project_store(selected), use_project_locations(selected):
            receipt = ready_result(intake.root, run_id, result_id=stopped.result_id)
            assert receipt is not None and receipt.result == stopped.result
            assert receipt.evidence.kind == "journal" and receipt.git.kind == "recovery"
            assert not stopped.reserved and stopped.observer_pending is None
        archive = shell.invoke(intake.root, "verify", run_id)
        assert archive["integrity"] == "valid" and archive["registry_match"] == "matched"
        runtime = resolve_runtime(selected, candidate, run_id)
        with use_project_store(runtime), use_project_locations(runtime):
            archived = Ledger(candidate).history.archived_state(candidate, run_id)
        assert archived["status"] == "cancelled"
        dispatch = (fixture / "a-two.start").read_text()
        assert (
            sum(
                event["event"] == "reconciled" and event.get("dispatch_id") == dispatch
                for event in archived["events"]
            )
            == 1
        )
    finally:
        (fixture / "release-siblings").touch()
        _kill(host)
        marker = control / "receiver.pid"
        if marker.is_file():
            _kill(Process.model_validate_json(marker.read_bytes()))
