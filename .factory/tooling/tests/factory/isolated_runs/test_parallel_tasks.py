"""Exercise concurrent Worktree tasks through the installed Local receiver."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
import yaml

from factory.checks.contracts import ExecutableCheck
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.isolated_runs import task_result, worktree
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import PilotQuestionView, Result, Run
from factory.isolated_runs.history import ready_result
from factory.isolated_runs.project import git
from factory.isolated_runs.receiver_read import process_started
from factory.isolated_runs.receiver_records import Process
from factory.locations import (
    CopyGrant,
    physical_checkout,
    resolve_project,
    resolve_runtime,
)
from factory.project.profile_io import use_project_locations
from factory.runtime.contracts import State
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests import python_client
from tests.factory.isolated_runs.local_capacity import (
    exclusive_installed_local_capacity as exclusive_installed_local_capacity,
)
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.isolated_runs.test_task_result import Project
from tests.factory.isolated_runs.test_task_result import project as project

pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or os.geteuid() == 0,
    reason="installed Local requires a personal macOS or Linux user",
)


def _client(shell: LocalShell, fixture: Path, *, barrier_timeout: int = 35) -> None:
    path = shell.bin / "codex"
    path.write_text(
        python_client(
            rf"""
import json, pathlib, subprocess, sys, time

if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.179.0")
    sys.exit(0)
if sys.argv[1:] == ["login", "status"]:
    sys.exit(0)
assert sys.argv[1] == "exec", sys.argv
sys.stdin.buffer.read()
args = json.loads(next(arg.split("=", 1)[1] for arg in sys.argv
                       if arg.startswith("mcp_servers.factory.args=")))
node, dispatch = args[-2:]
task = node.removeprefix("work-")
box = pathlib.Path({str(fixture)!r})
with (box / (task + ".start")).open("x") as started:
    started.write(dispatch)
deadline = time.monotonic() + {barrier_timeout}

def wait_for(path):
    while not path.is_file():
        assert time.monotonic() < deadline, path
        time.sleep(.02)
    return path.read_text()

record = json.loads(wait_for(box / "assignment.json"))
bridge = subprocess.Popen([sys.executable, *args],
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

def call(action, **fields):
    request = {{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {{
        "name": "factory_dispatch", "arguments": {{"action": action, **fields}},
    }}}}
    bridge.stdin.write(json.dumps(request) + "\n")
    bridge.stdin.flush()
    reply = json.loads(bridge.stdout.readline())["result"]
    assert not reply.get("isError"), reply
    return json.loads(reply["content"][0]["text"])

part = call("read_packet", chunk=1)
while part["next"] is not None:
    part = call("read_packet", chunk=part["next"], received=part["acknowledgement"])
call("ack_packet", received=part["acknowledgement"], materials=part["materials"])
if node == "review-final":
    call("submit_report", draft={{
        "run_id": record["run"], "node_id": node, "dispatch_id": dispatch,
        "source_hash": record["source"], "terminal": True, "outcome": "PASS",
        "summary": "Reviewed combined implementation", "verdict": "APPROVE",
        "stage_result": "APPROVE",
    }})
    bridge.stdin.close()
    assert bridge.wait(timeout=5) == 0
    for event in ({{"type": "thread.started", "thread_id": dispatch}},
                  {{"type": "turn.started"}}, {{"type": "turn.completed", "usage": {{}}}}):
        print(json.dumps(event), flush=True)
    sys.exit(0)
if task == "a-two":
    answer = call("ask", request_id="a-two-question", text="May task two proceed?")
    call("ack_answer", question_id=answer["question"], command_id=answer["command"],
         proof_file=answer["proof_file"])
    assert answer["answer"] == "Proceed", answer
if task in ["b-three", "c-four"] and record["overlap"]:
    (box / (task + ".barrier")).touch()
    peer = "c-four" if task == "b-three" else "b-three"
    wait_for(box / (peer + ".barrier"))
    wait_for(box / ("release-four" if record["conflict"] and task == "c-four" else "release-siblings"))
if task == "d-five":
    assert pathlib.Path("lib/a-two.txt").read_text() == "a-two\n"
path = pathlib.Path("lib") / (task + ".txt")
assert path.read_text() == "base\n"
path.write_text(task + "\n")
call("submit_report", draft={{
    "run_id": record["run"], "node_id": node, "dispatch_id": dispatch,
    "source_hash": record["source"], "terminal": True, "outcome": "PASS",
    "summary": "Changed " + str(path), "stage_result": "WRITES_READY",
    "write_result": {{"code": [str(path)], "tests": [task], "docs_current": "Internal."}},
}}, receipt_ids=["missing-test-receipt"] if task == "a-two" and record["reject"] else [])
bridge.stdin.close()
assert bridge.wait(timeout=5) == 0
for event in ({{"type": "thread.started", "thread_id": dispatch}},
              {{"type": "turn.started"}}, {{"type": "turn.completed", "usage": {{}}}}):
    print(json.dumps(event), flush=True)
"""
        )
    )
    path.chmod(0o700)


def _setup(
    intake: Intake, *, slots: int, conflict: bool, conjunction: bool, local_reports: bool = False
) -> None:
    path = intake.home.method / "factory.yaml"
    settings = yaml.safe_load(path.read_text())
    settings["implement"].pop("review_launch", None)
    settings["telemetry"]["enabled"] = False
    settings["agent_workers"].pop("teacher", None)
    settings["agent_workers"].pop("verifier", None)
    settings["native"]["max_parallel_agents"] = slots
    path.write_text(yaml.safe_dump(settings))
    original = intake.graph["tasks"].pop("label")
    gates = []
    tasks = ("a-two", "b-three", "c-four", "d-five")
    for task in tasks:
        name = f"lib/{task}.txt"
        (intake.root / name).write_text("base\n")
        inputs = [name]
        expression = f'test "$(cat {name})" = {task}'
        if task == "d-five":
            inputs.extend(f"lib/{other}.txt" for other in tasks[:-1])
            expression += "".join(
                f' && test "$(cat lib/{other}.txt)" = {other}' for other in tasks[:-1]
            )
            if conjunction:
                expression = (
                    'if test "$(cat lib/b-three.txt)" = b-three && '
                    'test "$(cat lib/c-four.txt)" = c-four; then exit 7; fi; exit 0'
                )
        check: ExecutableCheck = {
            "id": task,
            "kind": "static",
            "category": "project",
            "criteria": ["AC-01"],
            "method": "Check private or combined task outputs",
            "execution": {
                "argv": ["sh", "-c", expression],
                "cwd": ".",
                "timeout_seconds": 10,
                "inputs": inputs,
            },
        }
        if local_reports and task == "a-two":
            # The next writer must still integrate after a check leaves ignored files.
            (intake.root.parent / "local-toolchain").write_text("ready")
            (intake.root / ".gitignore").write_text("build/\n")
            check["execution"]["argv"][-1] += (
                ' && test "$(cat "$HOME/local-toolchain")" = ready'
                " && mkdir -p build/quality && echo checked > build/quality/summary"
            )
        gates.append(
            {
                "level": "slice",
                **{
                    key: value
                    for key, value in check.items()
                    if key not in {"criteria", "category"}
                },
                "for": {"paths_any": [name]},
            }
        )
        scope = [name]
        if task == "d-five":
            scope.append("lib/a-two.txt")
        if conflict and task == "c-four":
            scope.append("lib/b-three.txt")
        intake.graph["tasks"][task] = {
            **original,
            "scope": scope,
            "write_scope": [name],
            "depends_on": ["a-two"] if task == "d-five" else [],
            "required_checks": [check],
        }
    paths = [f"lib/{task}.txt" for task in tasks]
    final_check: ExecutableCheck = {
        "id": "combined",
        "kind": "static",
        "category": "project",
        "criteria": ["AC-01"],
        "method": "Check the exact combined outputs",
        "execution": {
            "argv": [
                "sh",
                "-c",
                " && ".join(
                    f'test "$(cat {p})" = {task}' for p, task in zip(paths, tasks, strict=True)
                ),
            ],
            "cwd": ".",
            "timeout_seconds": 10,
            "inputs": paths,
        },
    }
    gates.append(
        {
            "level": "final",
            **{
                key: value
                for key, value in final_check.items()
                if key not in {"criteria", "category"}
            },
        }
    )
    intake.graph["tasks"]["final"] = {
        **original,
        "kind": "integration",
        "independent_review": True,
        "scope": paths,
        "required_checks": [final_check],
        "depends_on": list(tasks),
    }
    intake.graph["tasks"]["final"].pop("write_scope", None)
    intake.gates.write_text(
        yaml.safe_dump(
            {"gates": [{"id": "project-regression", "at": ["implement.verify"], "checks": gates}]}
        )
    )
    intake.write()
    (intake.root / "owner-notes.txt").write_text("owner baseline\n")
    intake.commit()
    intake.approve()


def _kill(process: Process) -> None:
    if process_started(process.pid) == process.started:
        os.kill(process.pid, signal.SIGKILL)


def _install_receiver_cut(
    shell: LocalShell, fixture: Path, cut: str, *, suspend: bool = False
) -> None:
    """Stop the disposable Receiver once at the named handoff boundary."""
    if cut == "before-finished":
        file = shell.home.engine / "factory/runtime/implement_runtime.py"
        wrapper = """
_original_finish = finish_report_under_mutation
def finish_report_under_mutation(ledger, node_id, dispatch_id):
    _cut(dispatch_id)
    return _original_finish(ledger, node_id, dispatch_id)
"""
    else:
        file = shell.home.engine / "factory/isolated_runs/task_result.py"
        wrapper = """
_original_commit_writer = commit_writer
def commit_writer(directory, run, state, dispatch, record):
    _cut(dispatch)
    return _original_commit_writer(directory, run, state, dispatch, record)
"""
    with file.open("a") as source:
        source.write(
            f"""
def _cut(dispatch):
    import os, signal
    from pathlib import Path
    box = Path({str(fixture)!r})
    start = box / "a-two.start"
    if not start.is_file() or start.read_text() != dispatch:
        return
    try:
        marker = (box / "receiver-cut").open("x")
    except FileExistsError:
        return
    with marker:
        marker.write(str(os.getpid()))
    os.kill(os.getpid(), signal.{"SIGSTOP" if suspend else "SIGKILL"})
"""
            + wrapper
        )


def _install_observation_probe(shell: LocalShell, output: Path) -> None:
    """One run per disposable Host. Write only after it has entered manual hold."""
    with (shell.home.engine / "factory/isolated_runs/host.py").open("a") as source:
        source.write(
            f"\n_probe_output = Path({str(output)!r})\n"
            + """
from collections import deque
_interruptions = deque(maxlen=2)
_sample = {}
_start = Session.start
_observation_started = ObservationSession.started
_receive = ObservationSession.receive
_record = Session._record_outcome
_settle = Host._settle_delivery_outcome

def _probe_start(self, opener, resource, request):
    global _sample, _since
    _since = time.monotonic()
    _sample = dict(next_fact=request.next_fact, frames_ms=[])
    _start(self, opener, resource, request)

def _elapsed_ms():
    return round((time.monotonic() - _since) * 1000)

def _probe_started(self):
    _observation_started(self)
    _sample["command_ms"] = _elapsed_ms()

async def _probe_receive(self):
    try:
        frame = await _receive(self)
    except ObservationError:
        phase = getattr(self, "_phase", None)
        if phase and phase.expired():
            stage = "idle" if _sample["frames_ms"] else "first" if self._started else "open"
            _sample["timeout"] = "lease-cap" if phase.when() == self._deadline else stage
        raise
    if frame is not None:
        frames = _sample["frames_ms"]
        frames.append((frame.kind, _elapsed_ms()))
        del frames[:-4]
        if isinstance(frame, PageFrame):
            _sample["page_end"] = frame.payload.end
    return frame

def _probe_record(self, outcome):
    if outcome == "interrupted" and "stage" not in _sample:
        error = sys.exception()
        site = sys._getframe(1).f_code.co_name
        if error is not None:
            tb = error.__traceback__
            while tb and tb.tb_next:
                tb = tb.tb_next
            if tb:
                site += "/" + tb.tb_frame.f_code.co_name + ":" + str(tb.tb_lineno)
            _sample["error"] = type(error).__name__
            if error.__context__:
                _sample["context"] = type(error.__context__).__name__
        _sample.update(stage=site, failed_ms=_elapsed_ms())
    _record(self, outcome)

def _probe_settle(self, run, state, outcome, **kwargs):
    _settle(self, run, state, outcome, **kwargs)
    if outcome == "interrupted":
        _interruptions.append(_sample.copy())
        if state.held:
            pending = _probe_output.with_suffix(".tmp")
            pending.write_text(str(list(_interruptions)))
            pending.replace(_probe_output)

Session.start = _probe_start
ObservationSession.started = _probe_started
ObservationSession.receive = _probe_receive
Session._record_outcome = _probe_record
Host._settle_delivery_outcome = _probe_settle
"""
        )


def _install_shared_ledger_probe(shell: LocalShell, fixture: Path) -> None:
    """Observe the Receiver requesting the workflow lock after an answered worker settles."""
    file = shell.home.engine / "factory/isolated_runs/receiver_driver.py"
    with file.open("a") as source:
        source.write(
            f"""
import threading
from factory.runtime import run_journal as _test_journal

_test_box = Path({str(fixture)!r})
_test_next_actions = Ledger.next_actions
_test_storage_lock = _test_journal.storage_lock

def _test_next_actions_with_contention(self, *args, **kwargs):
    if (_test_box / "ledger-ready").exists() or self.read()["nodes"]["work-a-two"]["status"] != "done":
        return _test_next_actions(self, *args, **kwargs)
    owner = threading.get_ident()

    def report_lock(root, name, *, wait=False):
        if threading.get_ident() == owner:
            (_test_box / "ledger-requested").write_text("blocking" if wait else "nonblocking")
        return _test_storage_lock(root, name, wait=wait)

    _test_journal.storage_lock = report_lock
    try:
        (_test_box / "ledger-ready").touch()
        deadline = time.monotonic() + 20
        while not (_test_box / "ledger-held").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return _test_next_actions(self, *args, **kwargs)
    finally:
        _test_journal.storage_lock = _test_storage_lock

Ledger.next_actions = _test_next_actions_with_contention
"""
        )


def _assert_rejected_handoff(
    current: Callable[[], Run],
    read_journal: Callable[[], State],
    control: Path,
    fixture: Path,
) -> None:
    blocked = eventually(
        lambda: read_journal()["nodes"]["work-a-two"],
        lambda node: node["status"] == "blocked",
    )
    assert "Unknown or incomplete receipt" in blocked["reason"]
    run = current()
    assert run.resource_id is not None and run.result_id is None
    eventually(lambda: task_result.read_progress(control, run), lambda p: p.pending is None)
    assert (Path(run.resource_id) / "lib/a-two.txt").read_text() == "base\n"
    copy = run.task_copy_grants["a-two"].checkout.root.directory
    assert (copy / "lib/a-two.txt").read_text() == "a-two\n"
    assert not (fixture / "d-five.start").exists()


def _assert_receiver_recovered(
    control: Path, fixture: Path, read_journal: Callable[[], State], *, interrupted: bool
) -> None:
    if not interrupted:
        return
    killed = int((fixture / "receiver-cut").read_text())
    revived = Process.model_validate_json((control / "receiver.pid").read_bytes())
    assert revived.pid != killed
    dispatch = (fixture / "a-two.start").read_text()
    state = read_journal()
    for kind in ("reserved", "report_submitted", "finished", "task_integrated"):
        assert (
            sum(
                event["event"] == kind and event.get("dispatch_id") == dispatch
                for event in state["events"]
            )
            == 1
        )


def _check_observation_hold(fixture: Path, current: Callable[[], Run]) -> None:
    # The probe is only a signal. Confirm the durable, unrequested hold in Control.
    if not (fixture / "observation-interruptions").is_file():
        return
    run = current()
    if (
        run.wait_reason == "manual"
        and run.reason == "observation-interrupted"
        and run.reader_recovery is not None
        and not run.reader_recovery.requested
    ):
        pytest.fail(f"Observation exhausted before completion. phase={run.stage}/{run.operation}")


def _assert_archive(
    shell: LocalShell, root: Path, run_id: str, current: Callable[[], Run], fixture: Path
) -> None:
    # Reaching final review took up to 109s under load. Wait on the client's
    # marker before polling Control for the result and then the archive.
    def review_started() -> bool:
        _check_observation_hold(fixture, current)
        return (fixture / "review-final.start").is_file()

    try:
        eventually(review_started, bool, timeout=120)
    except pytest.fail.Exception as exc:
        exc.add_note("Missing review-final.start before waiting for the Control result")
        raise
    # Control can only collect the remaining artifacts after Runtime has a result.
    eventually(current, lambda run: run.result is not None, timeout=120)
    # The Host restart left 21 of 36 artifacts for serial collection under load.
    # Allow 5s per transfer (observed up to 4.25s) plus 15s for journal and Git.
    finished = eventually(current, lambda run: run.finished_at is not None, timeout=120)
    complete = shell.invoke(root, "status", run_id)
    assert finished.result_id is not None
    assert complete["finished_at"] == finished.finished_at
    assert complete["result_id"] == finished.result_id
    assert complete["result"]["outcome"] == "completed", complete
    selected = resolve_project(shell.home, root)
    assert selected is not None
    with use_project_store(selected), use_project_locations(selected):
        receipt = ready_result(root, run_id, result_id=complete["result_id"])
        assert receipt is not None and receipt.result.outcome == "completed"
        assert receipt.evidence.kind == "journal" and receipt.git.kind == "accepted"
        assert any(
            item.check_id == "combined" and item.outcome == "PASS" for item in receipt.checks
        )


def _assert_archive_cli(shell: LocalShell, root: Path, run_id: str) -> None:
    archive = shell.invoke(root, "verify", run_id)
    assert archive["integrity"] == "valid"
    assert any(
        item["check_id"] == "combined" and item["outcome"] == "PASS" for item in archive["checks"]
    )


def _mode_args(
    shell: LocalShell, root: Path, proposed: str, mode: str, *, dirty: bool
) -> list[str]:
    if mode != "worktree":
        return []
    args = ["--mode", mode]
    if dirty:
        (root / "owner-notes.txt").write_text("owner working edit\n")
        snapshot = shell.invoke(root, "preview", "--mode", mode, "--task", proposed)
        args.extend(("--snapshot", snapshot["snapshot"]))
    return args


def _wait_for_worker_question(
    shell: LocalShell,
    root: Path,
    current: Callable[[], Run],
    control: Path,
    fixture: Path,
    *,
    timeout: int = 65,
) -> PilotQuestionView:
    deadline = time.monotonic() + timeout
    while True:
        _check_observation_hold(fixture, current)
        run = current()
        terminal = run.result is not None or run.finished_at is not None
        if terminal or time.monotonic() >= deadline:
            failure = "Run ended" if terminal else "Timed out"
            pytest.fail(
                f"{failure} waiting for a worker question. "
                f"phase={run.stage}/{run.operation} wait_reason={run.wait_reason} "
                f"observation_interrupted={run.reason == 'observation-interrupted'} "
                f"worker_started={(fixture / 'a-two.start').is_file()} "
                f"receiver_pid_present={(control / 'receiver.pid').is_file()}"
            )
        if run.questions and run.questions[0].delivery == "open":
            question = run.questions[0]
            visible = shell.invoke(root, "status", run.id)["questions"][0]
            published = (visible["id"], visible["task_id"], visible["delivery"])
            assert published == (question.id, question.task_id, "open")
            return question
        time.sleep(0.25)


def _assert_replacement(
    resumed: subprocess.Popen[bytes] | None, shell: LocalShell, control: Path, receiver: Process
) -> None:
    # Check after real progress and before answering can wake another Host.
    if resumed is not None:
        assert resumed.poll() is None and int(shell.host_pid.read_text()) == resumed.pid
        assert Process.model_validate_json((control / "receiver.pid").read_bytes()) == receiver
        assert process_started(receiver.pid) == receiver.started


def _release_siblings(
    fixture: Path,
    control: Path,
    run: Run,
    read_journal: Callable[[], State],
    *,
    conflict: bool,
) -> None:
    (fixture / "release-siblings").touch()
    if not conflict:
        # d-five depends only on a-two, but both its positive and negative
        # checks require the sibling writes in the candidate before we answer.
        siblings = {(fixture / f"{task}.start").read_text() for task in ("b-three", "c-four")}
        eventually(
            lambda: set(task_result.read_progress(control, run).integrated),
            lambda integrated: integrated == siblings,
        )
        assert not (fixture / "d-five.start").exists()
    else:
        eventually(
            lambda: read_journal()["nodes"]["work-b-three"]["status"],
            lambda value: value == "done",
        )
        (fixture / "release-four").touch()


def _install_probes(shell: LocalShell, fixture: Path, mode: str, handoff: str) -> bool:
    if mode == "shared":
        _install_shared_ledger_probe(shell, fixture)
    else:
        _install_observation_probe(shell, fixture / "observation-interruptions")
    interrupted = handoff in {"before-finished", "after-finished"}
    if interrupted:
        _install_receiver_cut(shell, fixture, handoff)
    return interrupted


@pytest.fixture
def checkout_capacity(request: pytest.FixtureRequest, mode: str, slots: int) -> None:
    # Three real Worktree workers already compete inside this installed run.
    request.getfixturevalue(
        "exclusive_installed_local_capacity"
        if mode == "worktree" and slots == 3
        else "installed_local_capacity"
    )


@pytest.mark.level("e2e")
@pytest.mark.parametrize(
    ("mode", "slots", "conflict", "conjunction", "handoff"),
    [
        pytest.param("worktree", 3, False, False, "", id="worktree-3-False-False"),
        pytest.param("worktree", 3, True, False, "", id="worktree-3-True-False"),
        pytest.param("worktree", 3, False, True, "", id="worktree-3-False-True"),
        pytest.param("worktree", 1, False, False, "", id="worktree-1-False-False"),
        pytest.param("shared", 3, False, False, "", id="shared-3-False-False"),
        pytest.param("worktree", 1, False, False, "reject", id="rejected-handoff"),
        pytest.param("worktree", 1, False, False, "before-finished", id="before-finished"),
        pytest.param("worktree", 1, False, False, "after-finished", id="after-finished"),
    ],
)
@pytest.mark.usefixtures("checkout_capacity")
def test_installed_checkout_grants_and_combined_candidate(
    tmp_path: Path, mode: str, slots: int, conflict: bool, conjunction: bool, handoff: str
) -> None:
    fixture = tmp_path.resolve()
    shell = LocalShell(fixture / "home", fixture)
    interrupted = _install_probes(shell, fixture, mode, handoff)
    intake = Intake(shell.home, fixture)
    _setup(
        intake,
        slots=slots,
        conflict=conflict,
        conjunction=conjunction,
        local_reports=mode == "shared" or (slots == 1 and not handoff),
    )
    _client(shell, fixture)
    proposed = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    owner_head = git(intake.root, "rev-parse", "HEAD")
    owner_index = (intake.root / ".git/index").read_bytes()
    dirty_input = mode == "worktree" and (conflict or conjunction or slots == 1)
    run_id = shell.invoke(
        intake.root,
        "submit",
        "--accept-local-commit",
        "--key",
        "parallel",
        "--task",
        proposed,
        *_mode_args(shell, intake.root, proposed, mode, dirty=dirty_input),
    )["id"]
    registry = Registry(intake.root)
    control = selected.control_state / "memory" / "isolated-runs" / run_id / "receiver"
    host_pid = int(shell.host_pid.read_text())
    started = process_started(host_pid)
    assert started is not None
    host = Process(pid=host_pid, started=started)
    resumed = None

    def current() -> Run:
        with use_project_store(selected):
            return registry.get(run_id)

    def read_journal() -> State:
        resource = current().resource_id
        assert resource is not None
        runtime = resolve_runtime(selected, Path(resource), run_id)
        with use_project_store(runtime), use_project_locations(runtime):
            return Ledger(Path(resource)).read()

    overlap = mode == "worktree" and slots > 1
    try:
        run = current()
        assert run.intake is not None
        (fixture / "assignment.json").write_text(
            json.dumps(
                {
                    "run": run_id,
                    "source": run.intake.graph["sources"]["request"]["hash"],
                    "overlap": overlap,
                    "conflict": conflict,
                    "reject": handoff == "reject",
                }
            )
        )
        question = _wait_for_worker_question(shell, intake.root, current, control, fixture)
        assert question.task_id == "a-two"
        assert not (fixture / "d-five.start").exists()
        if overlap:
            eventually(
                lambda: all(
                    (fixture / f"{key}.barrier").is_file() for key in ("b-three", "c-four")
                ),
                bool,
            )
            run = current()
            assert len(run.task_copy_grants) == 3
            roots = {item.checkout.root.directory for item in run.task_copy_grants.values()}
            assert run.resource_id is not None
            assert len(roots) == 3 and Path(run.resource_id) not in roots
            for root in roots:
                assert git(root, "rev-parse", "--show-toplevel") == str(root)
            process = Process.model_validate_json((control / "receiver.pid").read_bytes())
            active = {}
            for key in ("b-three", "c-four"):
                dispatch = (fixture / f"{key}.start").read_text()
                lease = Lease.model_validate_json(
                    (control / "leases" / f"{dispatch}.request").read_bytes()
                )
                assert lease.task_copy is not None
                active[key] = (dispatch, lease.task_copy)
            dispatch, three = active["b-three"]
            _, four = active["c-four"]
            state = read_journal()
            runtime = resolve_runtime(selected, Path(run.resource_id), run_id)
            with use_project_locations(runtime):
                for field, foreign in (("grant", four.grant), ("input_sha256", four.input_sha256)):
                    swapped = three.model_copy(update={field: foreign})
                    with pytest.raises(Invalid, match="recorded checkout and dependency"):
                        task_result.verify_dispatch(control, run, state, swapped, dispatch)
            if not conflict and not conjunction:
                _kill(host)
                host_lock = selected.control_state / "memory/isolated-runs/host.lock"
                eventually(lambda: _free(host_lock), bool)
                with (fixture / "restarted.log").open("ab") as log:
                    resumed = subprocess.Popen(
                        [
                            str(shell.launcher),
                            "runs",
                            "--workspace",
                            str(intake.root),
                            "serve",
                            "--json",
                        ],
                        cwd=intake.root,
                        env=shell.env,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                    )
                assert (
                    Process.model_validate_json((control / "receiver.pid").read_bytes()) == process
                )
            _release_siblings(fixture, control, run, read_journal, conflict=conflict)
            _assert_replacement(resumed, shell, control, process)
        else:
            state = read_journal()
            for key in ("b-three", "c-four"):
                assert state["nodes"][f"work-{key}"]["status"] not in {
                    "reserved",
                    "running",
                    "unknown",
                }
            if mode == "shared":
                assert not current().task_copy_grants
        if conflict:
            blocked = eventually(
                lambda: read_journal()["nodes"]["work-c-four"],
                lambda node: node["status"] == "unknown",
            )
            assert "Task integration preimages changed: lib/b-three.txt" in blocked["reason"]
            run = current()
            assert run.result_id is None and not (fixture / "d-five.start").exists()
            for key in ("b-three", "c-four"):
                checkout = run.task_copy_grants[key].checkout.root.directory
                assert (checkout / f"lib/{key}.txt").read_text() == key + "\n"
            return
        shell.invoke(intake.root, "answer", run_id, question.id, "Proceed")
        if mode == "shared":
            # The exact workflow lock is already held when the Receiver requests it.
            eventually(lambda: (fixture / "ledger-ready").is_file(), bool)
            runtime = resolve_runtime(selected, intake.root, run_id)
            with (
                use_project_store(runtime),
                use_project_locations(runtime),
                Ledger(intake.root).locked(wait=True),
            ):
                (fixture / "ledger-held").touch()
                request = fixture / "ledger-requested"
                assert (
                    eventually(lambda: request.read_text() if request.is_file() else "", bool)
                    == "blocking"
                )
        if handoff == "reject":
            _assert_rejected_handoff(current, read_journal, control, fixture)
            return
        if conjunction:
            failed = eventually(
                lambda: [
                    receipt["result"]
                    for receipt in read_journal().get("executions", {}).values()
                    if receipt["node_id"] == "verify-d-five"
                    and receipt["spec"]["id"] == "d-five"
                    and receipt.get("result") is not None
                ],
                bool,
            )
            assert failed[0]["result"] == "FAIL" and failed[0]["exit_code"] == 7
            assert current().result_id is None
            return
        _assert_archive(shell, intake.root, run_id, current, fixture)
        if mode == "worktree":
            run = current()
            progress = task_result.read_progress(control, run)
            assert progress.pending is None and len(progress.integrated) == 4
            assert set(progress.copies["d-five"].issued.dependencies) == {"a-two"}
            assert git(intake.root, "rev-parse", "HEAD") == owner_head
            assert (intake.root / ".git/index").read_bytes() == owner_index
            expected = " M owner-notes.txt" if dirty_input else ""
            assert git(intake.root, "status", "--porcelain") == expected
            _assert_receiver_recovered(control, fixture, read_journal, interrupted=interrupted)
        _assert_archive_cli(shell, intake.root, run_id)
    except pytest.fail.Exception as exc:
        observation_probe = fixture / "observation-interruptions"
        if observation_probe.is_file():
            exc.add_note(f"Observation interruptions: {observation_probe.read_text()}")
        raise
    finally:
        (fixture / "release-siblings").touch()
        (fixture / "release-four").touch()
        if resumed is not None and resumed.poll() is None:
            resumed.kill()
            resumed.wait(timeout=5)
        _kill(host)
        mark = control / "receiver.pid"
        if mark.is_file():
            _kill(Process.model_validate_json(mark.read_bytes()))


def _free(path: Path) -> bool:
    import fcntl

    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def eventually[T](read: Callable[[], T], ready: Callable[[T], bool], *, timeout: int = 65) -> T:
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if ready(value):
            return value
        if time.monotonic() >= deadline:
            if isinstance(value, Run):
                pytest.fail(
                    f"Timed out after {timeout}s. phase={value.stage}/{value.operation} "
                    f"wait_reason={value.wait_reason} result_present={value.result is not None} "
                    f"receipt_present={value.result_id is not None}"
                )
            pytest.fail(f"Timed out after {timeout}s. Last value: {value!r}")
        time.sleep(0.1)


@pytest.mark.level("integration")
def test_local_recovery_checkpoint_rejects_replaced_authority(project: Project) -> None:
    registry = Registry(project.owner)
    ready = project.run.model_copy(update={"stage": "observe", "reserved": True})
    observed = registry.submit(ready.request, ready.config_path, lambda: ready)
    reconciliation = registry.change(observed.id, lambda run: run.transition("reconcile"))
    with pytest.raises(StaleCheckpoint):
        registry.apply(observed, lambda run: run)
    assert registry.apply(observed, lambda run: run, local_worktree_recovery=True) == reconciliation
    for changed in ({"stop_reason": "Owner stopped"}, {"start_attempt_id": "0" * 32}):
        registry.change(observed.id, partial(Run.model_copy, update=changed))
        with pytest.raises(StaleCheckpoint):
            registry.apply(observed, lambda run: run, local_worktree_recovery=True)
        registry.change(observed.id, lambda _: reconciliation)

    resumed = registry.change(observed.id, lambda run: run.transition("active"))
    assert registry.apply(reconciliation, lambda run: run, local_worktree_recovery=True) == resumed
    registry.change(
        observed.id,
        lambda run: run.transition("terminal", result=Result(outcome="failed", reason="Fixture")),
    )
    with pytest.raises(StaleCheckpoint):
        registry.apply(reconciliation, lambda run: run, local_worktree_recovery=True)


@pytest.mark.level("integration")
def test_rejected_integration_restores_only_an_exact_image(project: Project) -> None:
    issued = project.pin(project.base.tree)
    before = (project.candidate / "one").read_bytes()
    path, grant = project.writer(issued, "a")
    (path / "one").write_text("edited one\n")
    (path / "two").write_text("edited two\n")
    intent = project.preview(project.collect(issued, "a", grant, "one", "two"), issued.tree)
    assert project.apply(intent) == intent.after
    (project.candidate / "one").write_bytes(before)
    with pytest.raises(Invalid, match="needs reconciliation"):
        task_result._reconcile_intent(project.owner, project.run, intent, {}, destination="before")
    assert (project.candidate / "one").read_bytes() == before
    assert (project.candidate / "two").read_text() == "edited two\n"
    (project.candidate / "one").write_text("edited one\n")
    for _ in range(2):
        assert (
            task_result._reconcile_intent(
                project.owner, project.run, intent, {}, destination="before"
            )
            == intent.before
        )
    assert (project.candidate / "one").read_bytes() == before
    assert (project.candidate / "two").read_text() == "two\n"
    assert (path / "one").read_text() == "edited one\n"
    assert (path / "two").read_text() == "edited two\n"


@pytest.mark.level("integration")
def test_reentry_revalidates_dependencies_without_resetting_private_edits(project: Project) -> None:
    original = project.pin(project.base.tree, {"parent": "a" * 64})
    path, grant = project.writer(original, "consumer")
    original_one = (path / "one").read_bytes()
    run = project.run.model_copy(update={"task_copy_grants": {"consumer": grant}})
    prepared = task_result.TaskCopy(issued=original, grant=grant)
    progress = task_result.WorktreeProgress(tree=original.tree, copies={"consumer": prepared})
    receipts = {"parent": "b" * 64}
    refreshed = task_result.revalidate_writer(project.owner, run, progress, "consumer", receipts)
    assert refreshed.grant == grant and refreshed.issued.dependencies == receipts
    assert refreshed.issued.tree == original.tree
    assert (path / "one").read_bytes() == original_one
    (path / "one").write_text("unpublished task edit\n")
    with pytest.raises(task_result.TaskRevalidationRequired, match="Preserve private edits"):
        task_result.revalidate_writer(
            project.owner, run, progress, "consumer", original.dependencies
        )
    assert (path / "one").read_text() == "unpublished task edit\n"

    predecessor, predecessor_grant = project.writer(project.pin(project.base.tree), "parent")
    (predecessor / "two").write_text("accepted dependency\n")
    result = project.collect(project.pin(project.base.tree), "parent", predecessor_grant, "two")
    integrated = project.preview(result, project.base.tree)
    changed = progress.model_copy(update={"integrated": {"parent": integrated}})
    changed_receipts = {"parent": "c" * 64}
    with pytest.raises(task_result.TaskRevalidationRequired, match="needs revalidation"):
        task_result.revalidate_writer(project.owner, run, changed, "consumer", changed_receipts)
    assert (path / "one").read_text() == "unpublished task edit\n"
    assert (path / "two").read_text() == "two\n"

    # Simulate explicit operator reconciliation after preserving the old edit.
    (path / "one").write_bytes(original_one)
    (path / "two").write_text("accepted dependency\n")
    git(path, "read-tree", integrated.after)
    refreshed = task_result.revalidate_writer(
        project.owner, run, changed, "consumer", changed_receipts
    )
    assert refreshed.issued.tree == integrated.after and refreshed.grant == grant


@pytest.mark.level("integration")
@pytest.mark.parametrize("condition", ["foreign", "modified", "reserved"])
def test_preparation_never_writes_an_unproved_or_used_checkout(
    project: Project, condition: str
) -> None:
    issued = project.pin(project.base.tree)
    task = "incomplete"
    path = worktree.task_location(project.owner, project.run, task)
    options = ["--lock", "--reason", task_result._preparation_reason(issued, task)]
    git(
        project.owner,
        "worktree",
        "add",
        "--detach",
        "--no-checkout",
        *(options if condition != "foreign" else ()),
        "--",
        str(path),
        issued.start,
    )
    checkout = physical_checkout(path)
    run = project.run
    if condition == "modified":
        (path / "user-note").write_text("retain this edit\n")
    if condition == "reserved":
        grant = CopyGrant(checkout=checkout, token=project.grant.token)
        assert grant.acquire()
        run = run.model_copy(update={"task_copy_grants": {task: grant}})
    with pytest.raises(Invalid):
        task_result.prepare_checkout(project.owner, run, issued, task, recover_unissued=True)
    assert checkout == physical_checkout(path)
    assert not (checkout.git_dir.directory / "index").exists()
    assert {entry.name for entry in path.iterdir()} == (
        {".git", "user-note"} if condition == "modified" else {".git"}
    )
