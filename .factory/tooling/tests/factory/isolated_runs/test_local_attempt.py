"""Bound Local operations and the native worker's real report channel."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.environment import use_environment
from factory.isolated_runs import macos_worker, receiver_lifecycle
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import FrozenIntake
from factory.isolated_runs.local_attempt import await_attempt
from factory.runtime import implement_runtime, workflow_cli
from factory.runtime.contracts import LockedGraph
from factory.runtime.implement_runtime import (
    AttemptAddress,
    _attempt_address,
    _draft_evidence_snapshot,
    _install_macos_report,
    worker_report_ingress,
)
from factory.runtime.reports.review_findings import FindingHandoffError
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, digest, graph_identity, lock
from factory.runtime.workflow_sources import lock_source
from tests import python_client
from tests.factory.isolated_runs.test_home_receiver import NATIVE_PACKET_CLIENT
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or os.geteuid() == 0 or os.getegid() == 0,
    reason="Local report ingress requires an unprivileged worker",
)
def test_worker_cannot_request_registered_commands(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.ledger.init(fixture.g, fixture.config)
    node = "write-label"
    fixture.start(node)
    before = fixture.ledger.read()
    assignment = before["nodes"][node]
    dispatch = assignment["dispatch_id"]
    address = AttemptAddress(before["run_id"], node, dispatch, "c" * 64, assignment["handle"], 0)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "worker.sock"
        monkeypatch.setenv("FACTORY_PILOT_REPORT_SOCKET", str(path))
        monkeypatch.setenv("FACTORY_PILOT_NODE", node)
        monkeypatch.setenv("FACTORY_PILOT_DISPATCH", dispatch)
        parser = workflow_cli.build_parser(checks=True)
        args = parser.parse_args(
            [
                "--workspace",
                str(fixture.root),
                "run",
                node,
                "generate",
                "--request",
                "fixture",
                "--dispatch",
                dispatch,
            ]
        )
        with worker_report_ingress(
            fixture.ledger,
            address,
            path,
            worker_uid=os.geteuid(),
            worker_gid=os.getegid(),
            local=True,
        ):
            for identity in (dispatch, "d" * 32):
                with pytest.raises(ValueError, match="Worker request rejected"):
                    implement_runtime._worker_exchange(
                        path,
                        {
                            "action": "run-check",
                            "node_id": node,
                            "dispatch_id": identity,
                            "check_id": "generate",
                            "request_id": "fixture",
                        },
                        timeout=5,
                    )
            with pytest.raises(Invalid, match="Engine verification belongs to the receiver"):
                workflow_cli.run(args, parser)
    assert fixture.ledger.read() == before


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="Native Local evidence uses POSIX descriptors")
def test_draft_snapshot_checks_descriptors_and_stops_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "nested"
    directory.mkdir()
    path = directory / "evidence"
    path.write_bytes(b"evidence")
    name = "nested/evidence"
    deadline = time.monotonic() + 30
    assert _draft_evidence_snapshot(tmp_path, [name, "nested/missing"], deadline=deadline) == {
        name: digest(b"evidence"),
        "nested/missing": "DELETED",
    }
    actual = path.stat()
    nonregular = os.stat_result((stat.S_IFIFO, *actual[1:]))
    opens: list[tuple[object, int, int | None]] = []
    real_open = os.open

    def observed_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        *,
        dir_fd: int | None = None,
    ) -> int:
        opens.append((path, flags, dir_fd))
        return real_open(path, flags, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observed_open)
        patch.setattr(os, "fstat", lambda fd: nonregular)
        with pytest.raises(Invalid, match="regular file"):
            _draft_evidence_snapshot(tmp_path, [name], deadline=deadline)
    assert [(part, flags) for part, flags, fd in opens if fd is not None] == [
        ("nested", os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY),
        ("evidence", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),
    ]
    with monkeypatch.context() as patch:
        ticks = iter([0.0, 1.0])
        patch.setattr(time, "monotonic", lambda: next(ticks))
        with pytest.raises(Invalid, match="timed out"):
            _draft_evidence_snapshot(tmp_path, [name], deadline=1.0)


@pytest.mark.level("unit")
def test_stop_and_exit_keep_the_original_address_and_require_evidence() -> None:
    address = AttemptAddress("run", "work", "dispatch", "prompt-key", "session", 2)
    events: list[tuple[str, AttemptAddress]] = []
    exited = iter([False, True])

    def observe(current: AttemptAddress, stopped: bool) -> str | None:
        assert stopped
        events.append(("observe", current))
        return None

    result = await_attempt(
        address,
        observe=observe,
        stopped=lambda: True,
        request_stop=lambda current: events.append(("stop", current)),
        interval=0,
        exited=lambda: next(exited),
    )
    assert result is None
    assert events == [
        ("stop", address),
        ("observe", address),
        ("observe", address),
        ("observe", address),
    ]


@pytest.mark.level("integration")
@pytest.mark.skipif(sys.platform != "darwin" or os.geteuid() == 0, reason="Unprivileged Mac socket")
def test_native_client_corrects_finding_on_the_same_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as cleanup:
        f = WorkflowFixture(cleanup.callback)
        regression = "tests/label-regression.txt"
        f.g["tasks"]["label"]["scope"].append(regression)
        f.require_fixture_review()
        state = f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        assert f.verify()["outcome"] == "PASS"
        f.start("review-label")
        f.ledger.finish(
            "review-label",
            f.report(
                "review-label",
                "FAIL",
                verdict="NEEDS_WORK",
                findings=[
                    {
                        "id": "REV-1",
                        "status": "open",
                        "owner_role": "implementer",
                        "blocking": True,
                        "summary": "Fixture issue",
                        "evidence": "Independent evidence",
                    }
                ],
            ),
        )
        f.ledger.retry("write-label", "review", "Repair", "All workers stopped")
        f.start("write-label")
        node_id = "write-label"
        with f.ledger.locked():
            state = f.ledger.read()
            current = state["nodes"][node_id]
            dispatch_id = current["dispatch_id"]
            handle = current["handle"]
            assert handle is not None
            key = graph_identity([state["run_id"], dispatch_id, "prompt"])
            address = AttemptAddress(state["run_id"], node_id, dispatch_id, key, handle, 0)
            current["prompt_submitted"] = True
            f.ledger.save(
                state,
                "transport_requested",
                node=node_id,
                dispatch_id=dispatch_id,
                operation="prompt",
                session=handle,
                operation_key=key,
            )
        control = tmp_path.resolve()
        control.chmod(0o700)
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(f.root),
            config_path=str(state["config"]["_path"]),
            task="Fix local fixture",
            mode="worktree",
        )
        (control / "start.json").write_text(binding.model_dump_json())
        pending = control / "pending-report.json"
        # UNIX sockets have short path limits on Darwin.
        channel_root = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="of-", dir="/tmp"))
        channel = Path(channel_root) / "report.sock"
        draft = {key: value for key, value in f.report(node_id).items() if key != "files"}
        draft["write_result"]["tests"] = [regression]
        draft_root = control / "draft"
        (draft_root / "lib").mkdir(parents=True)
        (draft_root / "lib/example.dart").write_text("Corrected label")
        (draft_root / regression).parent.mkdir()
        (draft_root / regression).write_text("Fixture regression evidence")
        assert not (f.root / regression).exists()
        previous = f.ledger.read()

        def report(value: dict[str, Any]) -> dict[str, object]:
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "factory_dispatch",
                    "arguments": {"action": "submit_report", "draft": value},
                },
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    macos_worker.__file__,
                    "--mcp-stdio",
                    str(channel),
                    node_id,
                    dispatch_id,
                ],
                input=json.dumps(request) + "\n",
                capture_output=True,
                env={"PATH": "/usr/bin:/bin"},
                text=True,
                check=True,
                timeout=15,
            )
            body: dict[str, object] = json.loads(result.stdout)["result"]
            return body

        with (
            use_environment({CONTROL: str(control)}),
            worker_report_ingress(
                f.ledger,
                address,
                channel,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                macos_pending_path=pending,
                macos_draft_root=draft_root,
                local=True,
            ),
        ):
            rejected = report(draft)
            assert rejected.get("isError") is True
            assert "finding_updates for REV-1" in json.dumps(rejected)
            assert str(control) not in json.dumps(rejected)
            invalid = deepcopy(draft)
            invalid["finding_updates"] = [{"id": "REV-1", "status": "ready"}]
            missing_evidence = report(invalid)
            assert missing_evidence.get("isError") is True
            assert "Supply evidence for each finding_updates entry" in json.dumps(missing_evidence)
            assert not pending.exists()
            draft["finding_updates"] = [
                {"id": "REV-1", "status": "ready", "evidence": "Changed label"}
            ]
            incomplete = {key: value for key, value in draft.items() if key != "write_result"}
            rejected = report(incomplete)
            assert rejected.get("isError") is True
            assert "code, tests, docs" in json.dumps(rejected)
            assert not pending.exists()
            malformed = deepcopy(draft)
            malformed["write_result"]["docs_current"] = True
            rejected = report(malformed)
            assert rejected.get("isError") is True
            assert "For docs_current supply a nonblank reason string" in json.dumps(rejected)
            assert not pending.exists()

            now = 0.0

            def expire_before_admission(*args: Any, **kwargs: Any) -> None:
                nonlocal now
                now = 29.0
                _install_macos_report(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(time, "monotonic", lambda: now)
                patch.setattr(implement_runtime, "_install_macos_report", expire_before_admission)
                expired = report(draft)
                assert expired.get("isError") is True
                assert "Write evidence preflight timed out" in json.dumps(expired)
                assert not pending.exists()

            accepted = report(draft)
            assert accepted.get("isError") is None
            assert json.loads(pending.read_bytes())["draft"] == draft
            published = pending.read_bytes()

            now = 0.0
            reads = 0
            pending_version = implement_runtime._pending_report_version

            def expire_after_final_admission(path: Path) -> tuple[int, int, int] | None:
                nonlocal now, reads
                version = pending_version(path)
                reads += 1
                if reads == 2:
                    now = 29.0
                return version

            with monkeypatch.context() as patch:
                patch.setattr(time, "monotonic", lambda: now)
                patch.setattr(
                    implement_runtime, "_pending_report_version", expire_after_final_admission
                )
                expired = report({**draft, "summary": "expired replacement"})
                assert expired.get("isError") is True
                assert "Write evidence preflight timed out" in json.dumps(expired)
                assert reads == 2
                assert pending.read_bytes() == published

            assert report(incomplete).get("isError") is True
            assert pending.read_bytes() == published
            assert report(draft).get("isError") is None
            assert json.loads(pending.read_bytes())["draft"] == draft
            (control / "stop.json").write_text("{}")
            assert report({**draft, "summary": "late submission"}).get("isError") is True
            assert pending.read_bytes() == published
        assert f.ledger.read() == previous
        assert "verify-label" not in f.ledger.next_actions()["verification_tickets"]


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="Native Local evidence uses POSIX descriptors")
def test_pending_report_rejects_bad_write_type_and_accepts_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as cleanup:
        f = WorkflowFixture(cleanup.callback)
        f.init()
        node = "write-label"
        f.start(node)
        with f.ledger.locked():
            state = f.ledger.read()
            current = state["nodes"][node]
            dispatch = current["dispatch_id"]
            current["prompt_submitted"] = True
            f.ledger.save(
                state,
                "transport_requested",
                node=node,
                dispatch_id=dispatch,
                operation="prompt",
                session=current["handle"],
                operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
            )
        address = _attempt_address(f.ledger, node)
        control = tmp_path.resolve()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(f.root),
            config_path=str(state["config"]["_path"]),
            task="Fix local fixture",
            mode="worktree",
        )
        (control / "start.json").write_text(binding.model_dump_json())
        pending = control / "pending-report.json"
        draft = {key: value for key, value in f.report(node).items() if key != "files"}
        malformed = deepcopy(draft)
        malformed["write_result"]["docs_current"] = True
        with use_environment({CONTROL: str(control)}):
            with pytest.raises(FindingHandoffError) as exc:
                _install_macos_report(f.ledger, address, pending, malformed, [])
            assert exc.value.code == "write_schema"
            assert not pending.exists()
            locks_released = False
            with monkeypatch.context() as patch:

                def reject_read(root: Path, paths: list[str], *, deadline: float) -> dict[str, str]:
                    nonlocal locks_released
                    with lock(control / "receiver.lock"), f.ledger.locked():
                        assert not pending.exists()
                        locks_released = True
                    raise OSError("invalid evidence")

                patch.setattr(implement_runtime, "_draft_evidence_snapshot", reject_read)
                with pytest.raises(FindingHandoffError) as exc:
                    _install_macos_report(f.ledger, address, pending, draft, [])
                assert exc.value.code == "write_invalid"
                assert not pending.exists()
            assert locks_released
            _install_macos_report(f.ledger, address, pending, draft, [])
            published = pending.read_bytes()
            assert json.loads(published)["draft"] == draft

            def stop_during_read(
                root: Path, paths: list[str], *, deadline: float
            ) -> dict[str, str]:
                with lock(control / "receiver.lock"):
                    (control / "stop.json").write_text("{}")
                return _draft_evidence_snapshot(root, paths, deadline=deadline)

            monkeypatch.setattr(implement_runtime, "_draft_evidence_snapshot", stop_during_read)
            with pytest.raises(Invalid, match="Stop was recorded"):
                _install_macos_report(f.ledger, address, pending, {**draft, "summary": "late"}, [])
            assert pending.read_bytes() == published


@pytest.mark.level("integration")
@pytest.mark.skipif(sys.platform != "darwin" or os.geteuid() == 0, reason="Unprivileged Mac worker")
@pytest.mark.parametrize("cut", ["before-identity", "after-launch", "after-report", "turn-failed"])
def test_sequential_writers_continue_from_verified_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    with ExitStack() as cleanup:
        f = WorkflowFixture(cleanup.callback)
        profile = f.config["profiles"]["implementer"]
        profile["runner"] = "native"
        profile["harness"] = "codex"
        profile["enforcement"] = "instructions"
        profile.pop("connection", None)
        model = f.config["models"][profile["model"]]
        model["id"] = "fixture-model"
        model["effort"] = "high"
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        f.batch()
        task = f.g["tasks"]["second"]
        task.update(scope=["lib/second.dart"], depends_on=[])
        f.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
        writer = next(node for node in f.g["nodes"] if node["id"] == "write-second")
        f.g["agents"]["second-author"] = deepcopy(f.g["agents"]["author"])
        writer.update(owns=["lib/second.dart"], depends_on=[], agent="second-author")
        (f.root / "lib/second.dart").write_text("second-before")
        (f.root / ".gitignore").write_text(".factory/\n")
        git_env = {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", *args], cwd=f.root, env=git_env, text=True
            ).strip()

        git("init", "--template=", "-b", "main")
        git("add", ".")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "base",
        )
        base = git("rev-parse", "HEAD")
        locked_graph = TypeAdapter[LockedGraph](LockedGraph).validate_python(
            {
                **f.g,
                "sources": {
                    name: lock_source(f.root, source) for name, source in f.g["sources"].items()
                },
            }
        )
        intake = FrozenIntake(
            proposal_id="a" * 64,
            graph=locked_graph,
            graph_sha256=graph_identity(locked_graph),
            policy_sha256="b" * 64,
            source_files={},
        )
        state = f.ledger.init(f.g, f.config, managed_intake_sha256=intake.graph_sha256)
        control = tmp_path / "control"
        control.mkdir(mode=0o700)
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(f.root),
            config_path=str(f.config["_path"]),
            task="Two fixture authors",
            mode="worktree",
            base_sha=base,
        )
        (control / "start.json").write_text(binding.model_dump_json())
        channel_root = Path(
            cleanup.enter_context(tempfile.TemporaryDirectory(prefix="of-", dir="/tmp"))
        )
        drafts = tmp_path / "drafts"
        drafts.mkdir(mode=0o700)
        monkeypatch.setattr(
            macos_worker, "_draft_path", lambda _target, _run, dispatch: drafts / dispatch
        )
        monkeypatch.setattr(
            macos_worker, "_socket_path", lambda _run, dispatch: channel_root / dispatch
        )
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("CODEX_HOME", raising=False)
        script = tmp_path / "codex-fixture"
        starts = tmp_path / "starts"
        execution_gate = tmp_path / "execute-original"
        child_gate = tmp_path / "exit-original"
        source_hash = state["graph"]["sources"][task["source"]]["hash"]
        check_id = task["required_checks"][0]["id"]
        script.write_text(
            python_client(
                f"""
import json, pathlib, subprocess, sys, time
sys.stdin.buffer.read()
args = json.loads(next(item.split("=", 1)[1] for item in sys.argv
                       if item.startswith("mcp_servers.factory.args=")))
script, _, channel, node, dispatch = args[1:]
file = "lib/example.dart" if node == "write-label" else "lib/second.dart"
task = "label" if node == "write-label" else "second"
if node == "write-second":
    assert pathlib.Path("lib/example.dart").read_text() == "before+fixture"
path = pathlib.Path(file)
path.write_text(path.read_text() + "+fixture")
with pathlib.Path({str(starts)!r}).open("a") as launches:
    launches.write(node + "\\n")
if node == "write-label" and {cut!r} != "after-report":
    print(json.dumps({{"type": "turn.failed"}}), flush=True)
    deadline = time.monotonic() + 10
    while not pathlib.Path({str(child_gate)!r}).exists():
        assert time.monotonic() < deadline, "fixture exit gate timed out"
        time.sleep(0.02)
    sys.exit(1)
draft = {{
    "run_id": {state["run_id"]!r}, "node_id": node, "dispatch_id": dispatch,
    "source_hash": {source_hash!r}, "terminal": True, "outcome": "PASS",
    "summary": "Fixture handoff", "stage_result": "WRITES_READY",
    "write_result": {{"code": [file], "tests": [{check_id!r}], "docs_current": "Internal fixture."}},
}}
{NATIVE_PACKET_CLIENT}
call("submit_report", draft=draft)
bridge.stdin.close()
assert bridge.wait(timeout=5) == 0
for event in ({{"type": "thread.started", "thread_id": dispatch}},
              {{"type": "turn.started"}}, {{"type": "turn.completed"}}):
    print(json.dumps(event))
"""
            )
        )
        script.chmod(0o700)
        monkeypatch.setattr(macos_worker, "codex_executable", lambda: str(script))

        def wait_for_file(path: Path) -> None:
            deadline = time.monotonic() + 8
            while not path.is_file():
                assert time.monotonic() < deadline, f"Missing fixture checkpoint: {path.name}"
                time.sleep(0.02)

        original_spawn = macos_worker.spawn_helper
        launched: list[subprocess.Popen[bytes]] = []

        def spawn(profile: macos_worker.MacProfile) -> subprocess.Popen[bytes]:
            if cut == "before-identity":
                command = (
                    "import os, pathlib, sys, time\n"
                    "gate = pathlib.Path(sys.argv[1])\n"
                    "deadline = time.monotonic() + 10\n"
                    "while not gate.exists():\n"
                    "    assert time.monotonic() < deadline\n"
                    "    time.sleep(0.02)\n"
                    "os.execv(sys.executable, [sys.executable, *sys.argv[2:]])\n"
                )
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        command,
                        str(execution_gate),
                        "-I",
                        macos_worker.__file__,
                        "--invoke",
                        str(profile.invocation / "request.json"),
                    ],
                    cwd=profile.invocation,
                    env={"PATH": "/usr/bin:/bin"},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                process = original_spawn(profile)
            launched.append(process)
            return process

        def interrupted(*_args: object) -> None:
            raise InterruptedError("Host stopped after helper completion")

        def interrupted_wait(
            profile: macos_worker.MacProfile, helper: subprocess.Popen[bytes] | None
        ) -> None:
            assert helper is not None and helper.poll() is None
            if cut == "before-identity":
                assert not (profile.invocation / "helper.json").exists()
            else:
                wait_for_file(profile.invocation / "started.json")
                wait_for_file(starts)
            raise InterruptedError("Host stopped before final observation")

        with monkeypatch.context() as fault:
            fault.setattr(macos_worker, "spawn_helper", spawn)
            if cut == "turn-failed":
                macos_worker.drive_attempt(f.ledger, control, binding, "write-label")
                assert f.ledger.read()["nodes"]["write-label"]["status"] == "unknown"
                assert any(
                    "turn_failed" in str(event.get("reason"))
                    for event in f.ledger.read()["events"]
                    if event["event"] == "unknown"
                )
            else:
                if cut == "after-report":
                    fault.setattr(macos_worker, "_finalize_attempt", interrupted)
                else:
                    fault.setattr(macos_worker, "_wait_for_result", interrupted_wait)
                with pytest.raises(InterruptedError, match="Host stopped"):
                    macos_worker.drive_attempt(f.ledger, control, binding, "write-label")
        fresh = Ledger(f.root)
        dispatch = fresh.read()["nodes"]["write-label"]["dispatch_id"]
        original_start = control / "macos" / dispatch / "started.json"
        intent = json.loads((original_start.parent / "intent.json").read_bytes())
        if cut != "after-report":
            assert len(launched) == 1 and launched[0].poll() is None
            cleanup.callback(launched[0].wait, 12)
            cleanup.callback(child_gate.touch)
            cleanup.callback(execution_gate.touch)
            with use_environment({CONTROL: str(control)}):
                macos_worker.recover_interrupted_attempts(fresh, control, binding)
                assert fresh.read()["nodes"]["write-label"]["status"] == "unknown"
                assert not (original_start.parent / "released.json").exists()
                with pytest.raises(Invalid, match="QUEUED_COPY"):
                    f.claim("write-second")
                macos_worker.drive_attempt(fresh, control, binding, "write-label")
                [launch] = [
                    event
                    for event in fresh.read()["events"]
                    if event["event"] == "transport_requested"
                    and event.get("dispatch_id") == dispatch
                ]
                assert launch["operation_key"] == intent["address"]["operation_key"]
            execution_gate.touch()
            wait_for_file(original_start)
            wait_for_file(starts)
            child_gate.touch()
            assert launched[0].wait(12) == 0
            assert starts.read_text().splitlines() == ["write-label"]
            assert (f.root / "lib/example.dart").read_text() == "before"
            assert (f.root / "lib/second.dart").read_text() == "second-before"
            if cut == "turn-failed":
                _stop_after_mismatched_identity(f, binding, control, intake, original_start)
            else:
                with use_environment({CONTROL: str(control)}):
                    macos_worker.recover_interrupted_attempts(fresh, control, binding)
                    previous = fresh.read()
                    macos_worker.recover_interrupted_attempts(fresh, control, binding)
                    assert fresh.read() == previous
            released = json.loads((original_start.parent / "released.json").read_bytes())
            assert released["address"] == intent["address"]
            assert not (original_start.parent / "applied.json").exists()
            return
        started = original_start.read_bytes()
        assert (original_start.parent / "pending-report.json").is_file()
        assert (f.root / "lib/example.dart").read_text() == "before"
        with use_environment({CONTROL: str(control)}):
            original_start.write_text(
                json.dumps({**json.loads(started), "started": "wrong identity"})
            )
            macos_worker.recover_interrupted_attempts(fresh, control, binding)
            assert fresh.read()["nodes"]["write-label"]["status"] == "unknown"
            assert not (original_start.parent / "released.json").exists()
            assert (f.root / "lib/example.dart").read_text() == "before"
            with pytest.raises(Invalid, match="QUEUED_COPY"):
                f.claim("write-second")
            original_start.write_bytes(started)
            with monkeypatch.context() as missing_client:

                def unavailable() -> str:
                    raise FileNotFoundError("Native client removed after completion")

                missing_client.setattr(macos_worker, "codex_executable", unavailable)
                macos_worker.recover_interrupted_attempts(fresh, control, binding)
            assert fresh.read()["nodes"]["write-label"]["status"] == "done"
            assert (f.root / "lib/example.dart").read_text() == "before+fixture"
            macos_worker.recover_interrupted_attempts(fresh, control, binding)
        macos_worker.drive_attempt(fresh, control, binding, "write-second")
        macos_worker.drive_attempt(fresh, control, binding, "write-second")
        assert fresh.read()["nodes"]["write-second"]["status"] == "done"
        assert (f.root / "lib/example.dart").read_text() == "before+fixture"
        assert (f.root / "lib/second.dart").read_text() == "second-before+fixture"
        assert starts.read_text().splitlines() == ["write-label", "write-second"]
        assert git("rev-parse", "HEAD") == base


def _stop_after_mismatched_identity(
    f: WorkflowFixture,
    binding: Binding,
    control: Path,
    intake: FrozenIntake,
    start: Path,
) -> None:
    # The earlier cut tests source-mode launch. Supply a managed stop address
    # for that exact synthetic Ledger and verified original operation.
    scope = WorkerScope(
        address=RunAddress(factory_id="fixture", run_id=binding.run_id),
        resource_id=str(f.root),
        start_attempt_id="a" * 32,
    )
    managed = binding.model_copy(
        update={
            "task": intake.proposal_id,
            "intake": intake,
            "worker_scope": scope,
            "resource_id": scope.resource_id,
            "start_attempt_id": scope.start_attempt_id,
        }
    )
    (control / "start.json").write_text(managed.model_dump_json())
    # The original receiver fixture has returned. Use its own exited process
    # record format so public stop performs its actual receipt reconciliation.
    prior = subprocess.Popen(["/usr/bin/true"])
    prior.wait(timeout=5)
    (control / "receiver.pid").write_text(
        json.dumps({"pid": prior.pid, "started": "exited fixture"}), encoding="utf-8"
    )
    original = start.read_bytes()
    start.write_text(
        json.dumps({**json.loads(original), "started": "mismatched start"}), encoding="utf-8"
    )
    observed = receiver_lifecycle.stop(control, "Fixture stop", scope=scope)
    assert observed.result is None
    assert f.ledger.read()["nodes"]["write-label"]["status"] == "unknown"
    assert not (start.parent / "released.json").exists()
    start.write_bytes(original)
    observed = receiver_lifecycle.stop(control, "Fixture stop", scope=scope)
    assert observed.result is not None and observed.result.outcome == "cancelled"
    assert (start.parent / "released.json").is_file()
