"""Restart the real installed Controller and Receiver at a command receipt boundary."""

import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
import yaml

from factory.checks.contracts import ExecutableCheck
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.receiver_read import process_started
from factory.isolated_runs.receiver_records import Process
from factory.locations import resolve_project, resolve_runtime
from factory.project.profile_io import use_project_locations
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, lock
from tests import python_client
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_home_receiver import (
    NATIVE_PACKET_CLIENT,
    LocalShell,
    eventually,
)
from tests.factory.isolated_runs.test_public_intake import Intake

pytestmark = [
    pytest.mark.level("e2e"),
    pytest.mark.skipif(
        sys.platform not in {"darwin", "linux"} or os.geteuid() == 0,
        reason="requires an unprivileged installed native Local host",
    ),
]


def native_client(shell: LocalShell, assignment: Path, launches: Path) -> None:
    """Use the normal executable and protected MCP protocol with a deterministic peer."""
    client = shell.bin / "codex"
    client.write_text(
        python_client(
            f"""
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
with pathlib.Path({str(launches)!r}).open("a") as stream:
    stream.write(node + "\\n")
fixture = pathlib.Path({str(assignment)!r})
deadline = time.monotonic() + 10
while not fixture.is_file():
    assert time.monotonic() < deadline
    time.sleep(.02)
record = json.loads(fixture.read_text())
{NATIVE_PACKET_CLIENT}
assert node == "work-label", node
path = pathlib.Path("lib/example.dart")
assert path.read_text() == "before\\n"
path.write_text("label\\n")
call("submit_report", draft={{
    "run_id": record["run"], "node_id": node, "dispatch_id": dispatch,
    "source_hash": record["source"], "terminal": True, "outcome": "PASS",
    "summary": "Set the requested label", "stage_result": "WRITES_READY",
    "write_result": {{"code": [str(path)], "tests": ["behavior"], "docs_current": "Internal."}},
}})
bridge.stdin.close()
assert bridge.wait(timeout=5) == 0
for event in ({{"type": "thread.started", "thread_id": dispatch}},
              {{"type": "turn.started"}}, {{"type": "turn.completed", "usage": {{}}}}):
    print(json.dumps(event), flush=True)
"""
        )
    )
    client.chmod(0o700)


@pytest.mark.parametrize(("restart_host", "mode"), [(False, "shared"), (True, "worktree")])
@pytest.mark.usefixtures("installed_local_capacity")
def test_exit_after_completed_command_does_not_repeat_it(
    tmp_path: Path, restart_host: bool, mode: str
) -> None:
    root = tmp_path.resolve()
    shell = LocalShell(root / "home", root)
    intake = Intake(shell.home, root)
    settings = shell.home.method / "factory.yaml"
    config = yaml.safe_load(settings.read_text())
    del config["implement"]["review_launch"]
    config["telemetry"]["enabled"] = False
    del config["agent_workers"]["teacher"]
    del config["agent_workers"]["verifier"]
    settings.write_text(yaml.safe_dump(config))

    release = root / "release-check"
    command = (
        f"printf 'R5_EFFECT\\n'; while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.02; done; "
        'test "$(cat lib/example.dart)" = label'
    )
    check: ExecutableCheck = {
        "id": "behavior",
        "kind": "static",
        "category": "project",
        "criteria": ["AC-01"],
        "method": "Confirm the changed label",
        "execution": {
            "argv": ["sh", "-c", command],
            "cwd": ".",
            "timeout_seconds": 25,
            "inputs": ["lib/example.dart"],
        },
    }
    intake.gates.write_text(
        yaml.safe_dump(
            {
                "gates": [
                    {
                        "id": "project-regression",
                        "at": ["implement.verify"],
                        "checks": [
                            {
                                "level": "slice",
                                **{
                                    key: value
                                    for key, value in check.items()
                                    if key not in {"category", "criteria"}
                                },
                            }
                        ],
                    }
                ]
            }
        )
    )
    intake.graph["tasks"]["label"]["required_checks"] = [check]
    intake.write()
    (intake.root / "lib/example.dart").write_text("before\n")
    notes = intake.root / "notes.txt"
    notes.write_text("base\n")
    intake.commit()
    intake.approve()
    assignment = root / "assignment.json"
    launches = root / "worker-launches"
    native_client(shell, assignment, launches)
    proposal = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]
    locations = resolve_project(shell.home, intake.root)
    assert locations is not None
    owner_lock = locations.control_state / "memory/isolated-runs/host.lock"

    def host() -> subprocess.Popen[bytes]:
        with (root / "serve.log").open("ab") as log:
            return subprocess.Popen(
                [str(shell.launcher), "runs", "--workspace", str(intake.root), "serve", "--json"],
                cwd=intake.root,
                env=shell.env,
                start_new_session=True,
                stdout=log,
                stderr=log,
            )

    def host_locked() -> bool:
        if not owner_lock.is_file():
            return False
        try:
            with lock(owner_lock):
                return False
        except Invalid as exc:
            if isinstance(exc.__cause__, BlockingIOError):
                return True
            raise

    def stop(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)

    def kill_owned(process: Process) -> None:
        if process_started(process.pid) == process.started:
            os.kill(process.pid, signal.SIGKILL)

    with ExitStack() as cleanup:
        mode_args: tuple[str, ...] = ()
        if mode == "worktree":
            notes.write_text("owner changes\n")
            preview = shell.invoke(intake.root, "preview", "--mode", mode, "--task", proposal)
            mode_args = ("--mode", mode, "--snapshot", preview["snapshot"])
        command_args = (
            "submit",
            "--accept-local-commit",
            "--key",
            "restart",
            "--task",
            proposal,
            *mode_args,
        )
        run_id = shell.invoke(intake.root, *command_args)["id"]
        assert shell.invoke(intake.root, *command_args)["id"] == run_id
        host_pid = int(shell.host_pid.read_text())
        incarnation = process_started(host_pid)
        assert incarnation is not None and host_locked()
        original_host = Process(pid=host_pid, started=incarnation)
        cleanup.callback(kill_owned, original_host)
        registry = Registry(intake.root)
        with use_project_store(locations):
            original = registry.get(run_id)
        assert original.intake is not None
        assignment.write_text(
            json.dumps(
                {"run": run_id, "source": original.intake.graph["sources"]["request"]["hash"]}
            )
        )
        receiver = (
            locations.control_state / "memory/isolated-runs" / run_id / "receiver/receiver.pid"
        )
        eventually(receiver.is_file, bool)
        with use_project_store(locations):
            resource = registry.get(run_id).resource_id
        assert resource is not None
        workspace = Path(resource)
        runtime = resolve_runtime(locations, workspace, run_id)
        ledger = Ledger(workspace)

        def execution() -> tuple[str, Path]:
            with use_project_store(runtime), use_project_locations(runtime):
                if ledger.runs.observation_slice(workspace, run_id, 0, 1) is None:
                    return "", root
                state = ledger.read()
                for key, receipt in state.get("executions", {}).items():
                    path = runtime.state_home / receipt["output"].removeprefix(".factory/")
                    if path.is_file() and "R5_EFFECT" in path.read_text():
                        return key, path
            return "", root

        execution_id, output = eventually(execution, lambda pair: bool(pair[0]), timeout=65)
        earlier = Process.model_validate_json(receiver.read_bytes())
        os.kill(earlier.pid, signal.SIGSTOP)
        release.touch()

        def returned() -> bool:
            with use_project_store(runtime), use_project_locations(runtime):
                record = ledger.read()["executions"][execution_id]
                return record["status"] == "RUNNING" and "process_facts" in record

        try:
            eventually(returned, bool)
            if restart_host:
                kill_owned(original_host)
                eventually(host_locked, lambda held: not held)
        finally:
            os.kill(earlier.pid, signal.SIGKILL)
        if restart_host:
            cleanup.callback(stop, host())
        else:
            assert process_started(original_host.pid) == original_host.started
        final = eventually(
            lambda: shell.invoke(intake.root, "status", run_id),
            lambda row: row.get("finished_at") is not None,
            timeout=120,
        )
        assert final["result"]["outcome"] == "completed", final
        archive = shell.invoke(intake.root, "verify", run_id)
        assert archive["run_id"] == run_id
        assert archive["integrity"] == "valid" and archive["registry_match"] == "matched"
        [command_check] = [item for item in archive["checks"] if item["command_sha256"] is not None]
        assert command_check["check_id"] == "behavior" and command_check["outcome"] == "PASS"
        recovered = Process.model_validate_json(receiver.read_bytes())
        assert recovered != earlier
        assert launches.read_text().splitlines() == ["work-label"]
        assert output.read_text().splitlines().count("R5_EFFECT") == 1
        assert (intake.root / "lib/example.dart").read_text() == (
            "label\n" if mode == "shared" else "before\n"
        )
        assert notes.read_text() == ("base\n" if mode == "shared" else "owner changes\n")
        transfer = receiver.parent.parent / "terminal-input"
        capture = json.loads((transfer / "capture.json").read_bytes())
        database = locations.control_state / "memory/workflow.sqlite3"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            sizes = [
                size
                for (size,) in db.execute(
                    """SELECT length(body) FROM artifacts JOIN artifact_blobs USING (sha256)
                       WHERE run_id=? ORDER BY ordinal""",
                    (run_id,),
                )
            ]
            assert db.execute(
                "SELECT count(*) FROM incoming_artifacts WHERE run_id=?", (run_id,)
            ).fetchone() == (0,)
            [body] = db.execute(
                """SELECT blobs.body FROM artifacts JOIN artifact_blobs blobs USING (sha256)
                   WHERE run_id=? AND path LIKE ?""",
                (run_id, "%/checks/" + execution_id + ".log"),
            ).fetchone()
        # Publication consumes whichever prefix the live reader had committed at this cut.
        staged = capture["staged"]
        assert 0 <= staged <= len(sizes) == 6
        expected = {f"artifact-{staged}"} if staged < len(sizes) else set()
        assert {path.name for path in transfer.glob("artifact-*")} == expected
        if staged < len(sizes):
            marker = json.loads((transfer / f"artifact-{staged}/transfer.json").read_bytes())
            assert marker["request"]["window"] == {
                "start": staged,
                "until": len(sizes),
                "limit": len(sizes) - staged,
                "byte_limit": max(1, sum(sizes[staged:])),
            }
        assert not list(transfer.rglob("collect.bin"))
        assert (transfer / "journal/transfer.json").is_file()
        assert body.splitlines().count(b"R5_EFFECT") == 1
