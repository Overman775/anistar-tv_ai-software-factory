"""Exercise the installed launch boundary with a private shell, venv and Git checkout."""

import asyncio
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import sysconfig
import time
import venv
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest
import yaml
from examples.example_workflow import proposal as example_proposal

from factory.contracts.runs import FACT_PAGE_LIMIT, RunUpdate, ledger_fields
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    isolated_run_history,
    review_census,
    review_db,
    workflow_db,
)
from factory.database.sqlite.adapter import (
    artifact_placement,
    use_project_store,
    workflow_database_path,
)
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA
from factory.environment import use_environment
from factory.integrations import acpx
from factory.integrations.contracts import Installed, load_card
from factory.integrations.files import RECEIPT, inventory
from factory.isolated_runs import history, host, receiver, receiver_prepare, receiver_read
from factory.isolated_runs.archive_files import ResultReceipt
from factory.isolated_runs.binding import CONTROL, Binding, Lease, native_local_route, read_binding
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_BYTES,
    ClosedJournal,
    ClosedReadBudget,
    CollectRequest,
    PilotQuestionView,
    Run,
    decode_collect,
)
from factory.isolated_runs.environment import Environment, Resource, read_collect_header
from factory.isolated_runs.host import Host, _lock_path
from factory.isolated_runs.hosts import HostTarget
from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    EndFrame,
    ObservationDecoder,
    ObservationFrame,
    ObservationRequest,
    PageFrame,
    ReadyFrame,
    ViewFrame,
)
from factory.isolated_runs.project import (
    SUBMIT_OPERATOR,
    check_shared_checkout,
    prepare_bound_storage,
)
from factory.isolated_runs.project import (
    git as git_text,
)
from factory.isolated_runs.service import CONTROL_BOOTSTRAP
from factory.isolated_runs.worktree import call, installed_receiver_command
from factory.locations import Installation, attach_project, resolve_project, resolve_runtime
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import parse_yaml, use_project_locations
from factory.runtime.agent_commands import launcher_command
from factory.runtime.contracts import GraphTopology, State
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.history.artifact_ref import (
    Artifact,
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import control_config_path, load_config
from factory.runtime.workflow_core import Invalid, atomic_json, lock
from tests.factory.control.fixtures import saved_facts
from tests.factory.isolated_runs.local_capacity import (
    exclusive_installed_local_capacity as exclusive_installed_local_capacity,
)
from tests.factory.isolated_runs.local_capacity import (
    installed_local_capacity as installed_local_capacity,
)
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.project.test_local_config import installation_at, project_at
from tests.factory.project.test_local_config import installed as installed
from tests.factory.test_locations import git

pytestmark = [
    pytest.mark.level("integration"),
    pytest.mark.skipif(os.name != "posix", reason="Personal Control uses POSIX"),
]


class LocalShell:
    def __init__(self, home: Path, scratch: Path) -> None:
        self.home = installation_at(home)
        self.markers = scratch / "launches"
        self.host_pid = scratch / "host.pid"
        self.idle_mark = scratch / "idle returned"
        self.idle_resume = scratch / "finish idle handoff"
        self.bin = scratch / "native tools"
        self.bin.mkdir()
        self.env = {
            "HOME": str(scratch),
            "PATH": os.pathsep.join((str(self.bin), "/usr/bin", "/bin")),
            "PYTHONPATH": str(scratch / "injected"),
        }
        (scratch / "injected").mkdir()
        (scratch / "injected/factory.py").write_text("raise SystemExit('wrong Python package')\n")
        runtime = home / ".venv"
        venv.EnvBuilder(symlinks=True).create(runtime)
        self.python = runtime / "bin/python"
        site = (
            runtime
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        (site / "fixture-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
        self.launcher = home / "bin/factory"
        self.launcher.parent.mkdir()
        q = shlex.quote
        bootstrap = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from factory.cli import main
if os.environ.get("H5_FIXTURE_IDLE") and os.environ.get("FACTORY_CONTROL_BOOTSTRAP"):
    from factory.isolated_runs.host import Host
    serve = Host.serve
    mark = Path(os.environ["H5_FIXTURE_IDLE"])
    resume = Path(os.environ["H5_FIXTURE_RESUME"])
    def observe_idle(self, **kwargs):
        serve(self, **kwargs)
        mark.touch()
        deadline = time.monotonic() + 20
        while not resume.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    Host.serve = observe_idle
sys.exit(main(installation_home=Path(sys.argv.pop(1))))
"""
        self.launcher.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {q(str(self.markers))}\n"
            f'if [ "$4" = serve ]; then printf "%s\\n" "$$" > {q(str(self.host_pid))}; fi\n'
            f"exec {q(str(self.python))} -I -B -c {q(bootstrap)} "
            f'{q(str(self.home.engine))} {q(str(home))} "$@"\n'
        )
        self.launcher.chmod(0o700)

    def codex(self, *, authenticated: bool = True, version: str = "0.179.0") -> None:
        codex = self.bin / "codex"
        codex.write_text(
            "#!/bin/sh\n"
            f'[ "$*" = "login status" ] && exit {0 if authenticated else 1}\n'
            '[ "$#" = 1 ] && [ "$1" = "--version" ] || exit 17\n'
            f"printf '%s\\n' 'codex-cli {version}'\n"
        )
        codex.chmod(0o700)

    def command(self, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(self.launcher), "runs", "--workspace", str(root), *args, "--json"],
            cwd=root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )

    def invoke(self, root: Path, *args: str, code: int = 0) -> Any:
        result = self.command(root, *args)
        assert result.returncode == code, (result.stdout, result.stderr)
        reply = json.loads(result.stdout)
        return reply["result"] if code == 0 else reply["error"]["message"]


# Shared by standalone synthetic native clients, not imported into the product.
NATIVE_PACKET_CLIENT = """
bridge = subprocess.Popen([sys.executable, *args],
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

def call(action, **fields):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "factory_dispatch", "arguments": {"action": action, **fields},
    }}
    bridge.stdin.write(json.dumps(request) + "\\n")
    bridge.stdin.flush()
    reply = json.loads(bridge.stdout.readline())["result"]
    assert not reply.get("isError"), reply
    return json.loads(reply["content"][0]["text"])

part = call("read_packet", chunk=1)
while part["next"] is not None:
    part = call("read_packet", chunk=part["next"], received=part["acknowledgement"])
call("ack_packet", received=part["acknowledgement"], materials=part["materials"])
"""


def eventually[T](read: Callable[[], T], ready: Callable[[T], bool], *, timeout: int = 20) -> T:
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if ready(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.04)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the macOS Local check policy")
@pytest.mark.parametrize("mode", ["shared", "worktree"])
def test_required_factory_checker_is_rejected_before_control_starts(
    tmp_path: Path, mode: str
) -> None:
    shell = LocalShell(tmp_path / "home space", tmp_path)
    intake = Intake(shell.home, tmp_path)
    intake.profile.write_text(
        intake.profile.read_text().replace("id: intake", "id: renamed-project")
    )
    intake.register_factory_checker("tools/delivery")
    candidate = intake.root / "tools/delivery"
    candidate.mkdir(parents=True)
    started = tmp_path / "checker started"
    (candidate / "Makefile").write_text(f"all:\n\t@touch {shlex.quote(str(started))}\n")
    intake.commit()
    intake.approve()
    proposed = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]

    mode_args = ["--mode", "worktree"] if mode == "worktree" else []
    failure = shell.invoke(
        intake.root,
        "submit",
        "--accept-local-commit",
        "--key",
        "delivery",
        "--task",
        proposed,
        *mode_args,
        code=1,
    )
    assert failure.startswith("CHECK_CAPABILITY_UNAVAILABLE: delivery-checker in tools/delivery")
    assert "loopback sockets and process signals" in failure
    assert "This required check needs a qualified execution environment" in failure
    assert not started.exists()
    assert shell.invoke(intake.root, "list") == []
    assert all(" serve" not in line for line in shell.markers.read_text().splitlines())


def test_installed_linux_local_does_not_replace_supervised_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as platform:
        platform.setattr(sys, "platform", "linux")
        assert native_local_route("shared", installed=True, has_intake=True, remote=False)
        assert native_local_route("worktree", installed=True, has_intake=True, remote=False)
        assert not native_local_route("shared", installed=False, has_intake=True, remote=False)
        assert not native_local_route("worktree", installed=True, has_intake=False, remote=False)
        assert not native_local_route("container", installed=True, has_intake=True, remote=False)
        assert not native_local_route("shared", installed=True, has_intake=True, remote=True)


@pytest.mark.parametrize(
    ("mode_args", "default", "route"),
    [
        (("--mode", "container"), "shared", "Docker"),
        (("--mode", "container", "--host", "unconfigured"), "shared", "OpenSandbox"),
        ((), "container", "Docker"),
    ],
)
def test_installed_submit_rejects_unqualified_container_routes_before_registration(
    installed: Installation,
    tmp_path: Path,
    mode_args: tuple[str, ...],
    default: str,
    route: str,
) -> None:
    method = installed.method / "factory.yaml"
    config = yaml.safe_load(method.read_text())
    config["execution"]["workspace"] = default
    config["execution"]["container"] = {"image": "fixture:unused"}
    method.write_text(yaml.safe_dump(config))
    intake = Intake(installed, tmp_path)
    intake.approve()
    proposed = intake.propose()["id"]

    # Use the real registration path with an installation that has no launcher.
    # If intake proceeds, it will fail on the launcher before any host can start.
    assert not (installed.home.directory / "bin/factory").exists()
    if route == "OpenSandbox":
        directory = intake.root / ".factory"
        directory.mkdir(exist_ok=True)
        (directory / "hosts.local.yaml").write_text(
            "hosts:\n"
            "  unconfigured:\n"
            "    provider: opensandbox\n"
            "    endpoint: https://sandbox.example.invalid\n"
            "    api_key_env: FACTORY_TEST_UNUSED_KEY\n"
        )
    error = intake.invoke(
        "submit",
        "--key",
        "strict",
        "--task",
        proposed,
        "--accept-local-commit",
        *mode_args,
        code=1,
        wake_host=True,
    )
    assert error == f"EXECUTION_ROUTE_UNAVAILABLE: Installed {route} execution is not qualified."
    assert intake.invoke("list") == []
    assert not tuple(tmp_path.glob("project-factory-*"))


def test_installed_control_holds_an_existing_remote_request_before_probe(
    installed: Installation, tmp_path: Path
) -> None:
    intake = Intake(installed, tmp_path)
    intake.approve()
    proposed = intake.propose()["id"]
    run_id = intake.submit(proposed)["id"]
    locations = resolve_project(installed, intake.root)
    assert locations is not None
    registry = Registry(intake.root)
    target = HostTarget(
        name="fixture",
        origin="https://sandbox.example.invalid",
        key_env="FACTORY_TEST_UNUSED_KEY",
    )
    reason = "EXECUTION_ROUTE_UNAVAILABLE: Installed OpenSandbox execution is not qualified."
    with use_project_store(locations), use_project_locations(locations):
        queued = registry.get(run_id)
        # Represent a container request retained from before the intake guard.
        registry.change(
            run_id,
            lambda run: run.model_copy(
                update={
                    "mode": "container",
                    "request": queued.request.model_copy(
                        update={"mode": "container", "host": target.name}
                    ),
                    "target": target,
                    "image": "fixture:unused",
                }
            ),
        )
        assert registry.admit(Host(intake.root)._run_limit) == {}
        held = registry.get(run_id)
        assert held.operation == "queue" and held.wait_reason == "configuration"
        assert held.reason == reason and held.target == target
        assert not held.reserved and held.resource_id is None and held.create_intent is None
        with pytest.raises(Invalid, match="Installed OpenSandbox execution is not qualified"):
            Environment(intake.root, held)


def test_readiness_probe_cannot_displace_starting_host(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    owner = _lock_path(root)
    probing = Event()
    release = Event()

    @contextmanager
    def overlap(path: Path, *, wait: bool = False) -> Iterator[None]:
        # Hold the readiness probe until the starter needs to wait or returns.
        if probing.is_set() and wait:
            release.set()
        with lock(path, wait=wait):
            if path == owner and not probing.is_set():
                probing.set()
                assert release.wait(10)
            yield

    with (
        patch.object(host, "lock", overlap),
        patch.object(Host, "serve") as serve,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        probe = pool.submit(host._host_running, root)
        try:
            assert probing.wait(10)
            host.serve(root)
        finally:
            release.set()
        assert not probe.result()
        serve.assert_called_once()
        assert not host._host_running(root)


@pytest.mark.usefixtures("installed_local_capacity")
def test_real_installed_shell_detaches_control_and_rejects_unqualified_runs(tmp_path: Path) -> None:
    shell = LocalShell(tmp_path / "home space", tmp_path)
    folder = tmp_path / "workspace space"
    folder.mkdir()
    intake = Intake(shell.home, folder)
    method = shell.home.method / "factory.yaml"
    config = yaml.safe_load(method.read_text())
    config["agent_workers"]["implementer"]["enforcement"] = "required"
    method.write_text(yaml.safe_dump(config))
    hostile = intake.root / ".factory/tooling/bin/cli"
    hostile.parent.mkdir(parents=True)
    marker = tmp_path / "wrong launcher"
    hostile.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 2\n")
    hostile.chmod(0o700)
    intake.commit()
    intake.approve()
    proposed = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)

    def read_status() -> list[str | None]:
        with use_project_store(selected):
            return [run.reason for run in registry.list()]

    saved = shell.launcher.with_suffix(".saved")
    shell.launcher.rename(saved)
    args = ("submit", "--accept-local-commit", "--key", "one", "--task", proposed)
    try:
        assert "launcher unavailable" in intake.invoke(*args, code=1, wake_host=True)
        assert read_status() == []
        shell.launcher.write_text("#!/bin/sh\nexit 19\n")
        shell.launcher.chmod(0o700)
        assert "Control did not start" in intake.invoke(*args, code=1, wake_host=True)
        assert read_status() == []
    finally:
        saved.replace(shell.launcher)

    # No Codex executable is present on the selected PATH. That is the next
    # operation's blocker, even though this method has optional ACPX profiles.
    shell.env["H5_FIXTURE_IDLE"] = str(shell.idle_mark)
    shell.env["H5_FIXTURE_RESUME"] = str(shell.idle_resume)
    first = shell.invoke(intake.root, *args)
    reasons = eventually(
        read_status, lambda rows: len(rows) == 1 and "codex unavailable" in str(rows)
    )
    assert "Repair the selected client" in str(reasons)
    shell.codex()

    wake = selected.control_state / "memory/isolated-runs/wake.lock"
    launches_before = shell.markers.read_text().count(" submit ")
    with ThreadPoolExecutor(max_workers=2) as clients:
        with lock(wake, wait=True):
            try:
                eventually(shell.idle_mark.exists, bool)
                a = clients.submit(shell.invoke, intake.root, *args)
                b = clients.submit(
                    shell.invoke,
                    intake.root,
                    "submit",
                    "--accept-local-commit",
                    "--key",
                    "two",
                    "--task",
                    proposed,
                )
                eventually(
                    lambda: shell.markers.read_text().count(" submit "),
                    lambda launches: launches == launches_before + 2,
                )
                assert len(read_status()) == 1
                assert not a.done() and not b.done()
            finally:
                shell.idle_resume.touch()
        assert a.result()["id"] == first["id"]
        assert b.result()["id"] != first["id"]

    eventually(
        read_status,
        lambda rows: (
            len(rows) == 2
            and all(
                "requires native Codex profiles with instructions" in str(row)
                or "Native Local requires an unprivileged user on macOS or Linux" in str(row)
                for row in rows
            )
        ),
    )
    with use_project_store(selected):
        assert all(not run.reserved and run.resource_id is None for run in registry.list())
    shell.env[CONTROL_BOOTSTRAP] = "different generation"
    assert "launch project or generation changed" in shell.invoke(intake.root, "serve", code=1)
    del shell.env[CONTROL_BOOTSTRAP]
    launched = shell.markers.read_text().splitlines()
    assert any("serve" in line and "workspace space" in line for line in launched)
    shell.invoke(intake.root, "status", first["id"])
    shell.invoke(intake.root, "list")
    assert sum("serve" in line for line in shell.markers.read_text().splitlines()) == sum(
        "serve" in line for line in launched
    )
    assert not marker.exists()
    assert not (intake.root / ".factory/.venv").exists()
    assert not (intake.root / ".factory/memory").exists()


@pytest.mark.usefixtures("installed_local_capacity")
def test_installed_owner_can_answer_stop_and_resume_watch(tmp_path: Path) -> None:
    shell = LocalShell(tmp_path / "home space", tmp_path)
    shell.codex(authenticated=False)
    intake = Intake(shell.home, tmp_path)
    intake.approve()
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = Intake(shell.home, other_dir)
    other.approve()
    run_id = intake.submit(intake.propose()["id"])["id"]
    foreign_id = other.submit(other.propose()["id"])["id"]
    foreign = shell.invoke(other.root, "stop", foreign_id, "Finish other fixture")
    assert foreign["result"]["outcome"] == "cancelled"
    foreign_cursor = shell.invoke(other.root, "watch", foreign_id)["cursor"]

    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)
    question = PilotQuestionView(
        id="fixture-question",
        text="Continue?",
        task_id="label",
        node_id="work-label",
        purpose="choice",
        dispatch_id="a" * 32,
        epoch=2,
        delivery="open",
    )
    with use_project_store(selected), use_project_locations(selected):
        before = registry.change(
            run_id, lambda run: run.model_copy(update={"questions": (question,)})
        )
        checkpoint = saved_facts(registry, run_id)[-1][0]

    assert "Unknown isolated run" in shell.invoke(
        other.root, "answer", run_id, question.id, "Yes", code=1
    )
    assert "Unknown isolated run" in shell.invoke(other.root, "stop", run_id, "Wrong run", code=1)
    assert "Unknown isolated run" in shell.invoke(other.root, "watch", run_id, code=1)
    assert "Unknown isolated run" in shell.invoke(other.root, "status", run_id, code=1)
    assert "Invalid run cursor" in shell.invoke(
        intake.root, "watch", run_id, "--after", foreign_cursor, code=1
    )

    git(intake.root, "config", "--local", SUBMIT_OPERATOR, str(os.geteuid() + 1))
    assert "restricted to the designated operator" in shell.invoke(
        intake.root, "answer", run_id, question.id, "Wrong owner", code=1
    )
    assert "restricted to the designated operator" in shell.invoke(
        intake.root, "stop", run_id, "Wrong owner", code=1
    )
    before_stop = shell.invoke(intake.root, "status", run_id)
    assert before_stop["questions"][0]["id"] == question.id
    assert "result_id" not in before_stop
    git(intake.root, "config", "--local", "--unset", SUBMIT_OPERATOR)

    with use_project_store(selected):
        assert registry.get(run_id) == before
        assert registry.pending_answers(run_id) == []

    # Hold the fixture host's real arbitration lock so the CLI can wake
    # Control without allowing a worker to start while the scenario runs.
    host_lock = selected.control_state / "memory/isolated-runs/host.lock"
    with lock(host_lock):
        try:
            first = shell.invoke(intake.root, "answer", run_id, question.id, "Yes")
            assert first["state"] == "recorded"
            assert first["question_id"] == question.id
            assert first["dispatch_id"] == question.dispatch_id and first["epoch"] == question.epoch
            assert shell.invoke(intake.root, "answer", run_id, question.id, "Yes") == first
            assert "already has a different answer" in shell.invoke(
                intake.root, "answer", run_id, question.id, "No", code=1
            )
            stopped = shell.invoke(intake.root, "stop", run_id, "Finish this fixture")
            assert stopped["result"]["outcome"] == "cancelled"
            assert shell.invoke(intake.root, "status", run_id)["result_id"] == stopped["result_id"]
            assert shell.invoke(intake.root, "stop", run_id, "Finish this fixture") == stopped
        finally:
            with use_project_store(selected), use_project_locations(selected):
                registry.stop(run_id, "Clean up test-owned queued work")

    watched = shell.command(intake.root, "watch", run_id, "--after", checkpoint)
    assert watched.returncode == 0, (watched.stdout, watched.stderr)
    events = [json.loads(line) for line in watched.stderr.splitlines()]
    assert [event["kind"] for event in events] == [
        "answer_command_recorded",
        "checkpoint",
        "stop_requested",
    ]
    assert all(event["address"] == stopped["address"] for event in events)
    assert events[0]["data"]["command_id"] == first["command_id"]
    assert events[1]["data"]["result_id"] == stopped["result_id"]
    assert events[-1]["data"]["reason"] == "Finish this fixture"
    assert len({event["cursor"] for event in events}) == len(events)
    full_watch = shell.command(intake.root, "watch", run_id)
    assert full_watch.returncode == 0
    [old_checkpoint] = [
        event
        for event in map(json.loads, full_watch.stderr.splitlines())
        if event["cursor"] == checkpoint
    ]
    assert old_checkpoint["kind"] == "checkpoint" and "result_id" not in old_checkpoint["data"]
    cursor = json.loads(watched.stdout)["result"]["cursor"]
    assert cursor == events[-1]["cursor"]
    resumed = shell.command(intake.root, "watch", run_id, "--after", cursor)
    assert resumed.returncode == 0 and resumed.stderr == ""
    assert json.loads(resumed.stdout) == {"ok": True, "result": {"cursor": cursor}}


def test_acpx_readiness_uses_the_shared_pin_and_project_bridge(
    installed: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = Intake(installed, tmp_path)
    installation = attach_project(installed, intake.root)
    card_path = installed.method / "integrations/acpx/integration.yaml"
    card_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FACTORY_ROOT / "integrations/acpx/integration.yaml", card_path)
    card = load_card(card_path)
    version = card.source.version
    assert version is not None
    component = installed.home.directory / acpx.CLIENT_DIRECTORY
    client = acpx.client_path(component)
    client.parent.mkdir(parents=True)
    manifest = component / "node_modules/acpx/package.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"name": "acpx", "version": version}))
    bridge = intake.root / "fixture-bridge"
    bridge.write_text("#!/bin/sh\nexit 18\n")
    bridge.chmod(0o700)
    marker = tmp_path / "version invocation"
    monkeypatch.setenv("H5_UNAPPROVED_VERSION_ENV", "present in the caller")

    def write_client(reported: str) -> None:
        client.write_text(
            "#!/bin/sh\n"
            '[ "$#" = 1 ] && [ "$1" = "--version" ] || exit 11\n'
            '[ -z "${H5_UNAPPROVED_VERSION_ENV-}" ] && [ "$PWD" -ef "$HOME" ] || exit 12\n'
            f"printf 'version\\n' >> {shlex.quote(str(marker))}\n"
            f"printf '%s\\n' {shlex.quote(reported)}\n"
        )
        client.chmod(0o700)
        receipt = Installed(source=card.source, skill_path=None, files=inventory(component))
        atomic_json(component / RECEIPT, receipt.model_dump(mode="json"))

    write_client(version)
    with use_project_store(installation), use_project_locations(installation):
        config = load_config(installed.method / "factory.yaml")
        graph = cast(GraphTopology, example_proposal())
        profile_id = "implementer-deepseek"
        graph["agents"]["author"]["profile"] = profile_id
        connection = config["profiles"][profile_id]["connection"]
        config["acpx"]["connections"][connection]["command"] = "./fixture-bridge"
        receiver_prepare.check_local_readiness(intake.root, graph, config)
        assert not marker.exists()
        receiver_prepare.check_local_readiness(intake.root, graph, config, verify_version=True)
        assert marker.read_text() == "version\n"

        misplaced = installed.method / bridge.name
        bridge.rename(misplaced)
        with pytest.raises(Invalid, match="project/fixture-bridge"):
            receiver_prepare.check_local_readiness(intake.root, graph, config, verify_version=True)
        misplaced.rename(bridge)

        with client.open("a") as file:
            file.write("# damaged inventory\n")
        with pytest.raises(Invalid, match="Shared integration file differs"):
            receiver_prepare.check_local_readiness(intake.root, graph, config)
        assert marker.read_text() == "version\n"

        write_client("0.0.0")
        with pytest.raises(Invalid, match="returned '0.0.0'"):
            receiver_prepare.check_local_readiness(intake.root, graph, config, verify_version=True)
        assert marker.read_text() == "version\nversion\n"


@pytest.mark.parametrize("mode", ["shared", "worktree"])
@pytest.mark.usefixtures("installed_local_capacity")
def test_detached_receiver_replays_pinned_journal_and_rejects_changed_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    shell = LocalShell(tmp_path / "approved home", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    folder = tmp_path / "checkout space"
    folder.mkdir()
    intake = Intake(shell.home, folder)
    intake.approve()
    proposal = intake.propose()["id"]
    mode_args = ("--mode", "worktree") if mode == "worktree" else ()
    submitted = intake.invoke(
        "submit", "--accept-local-commit", "--task", proposal, "--key", "local", *mode_args
    )
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)
    with use_project_store(selected), use_project_locations(selected):
        prepare_bound_storage(intake.root, provision=True)
        queued = registry.get(submitted["id"])
        registry.admit(lambda _: 1)
        admitted = registry.get(submitted["id"])
        config = load_config(control_config_path(intake.root, admitted.config_path))
        assert admitted.intake is not None
        graph = load_run_intake(intake.root, admitted.config_path, admitted.intake)
        shell.codex(authenticated=False)
        with pytest.raises(
            Invalid, match="Codex login is unavailable for the selected native route"
        ):
            receiver_prepare.check_local_readiness(intake.root, graph, config, verify_version=True)
        shell.codex()
        Host(intake.root).tick(admitted, 0)
        run = registry.get(submitted["id"])
        assert run.operation == "startup" and run.prepared_at is not None
        assert run.copy_grant is not None
        environment = Environment(intake.root, run)
        resource = environment.reconcile()
        assert isinstance(resource, Path)
        assert run.copy_grant.checkout.root.directory == resource
        run.copy_grant.verify()
        binding = read_binding(environment.directory)
        command = launcher_command("runs", "status", run.id)
        assert shlex.split(command)[0] == str(shell.launcher)

    managed = resolve_runtime(selected, resource, run.id)
    with (
        use_project_store(managed),
        use_project_locations(managed),
        use_environment(
            {
                CONTROL: str(environment.directory),
            }
        ),
    ):
        config = load_config(control_config_path(resource, run.config_path))
        assert run.intake is not None
        graph = load_run_intake(resource, run.config_path, run.intake)
        ledger = Ledger(resource)
        frozen = ledger.init(graph, config, managed_intake_sha256=run.intake.graph_sha256)
        ledger.runs.store_artifact(
            resource,
            run.id,
            Artifact(
                f".factory/memory/history/{run.id}/before-close", "attachment", b"private body"
            ),
        )
        ledger.runs.store_artifact(
            resource,
            run.id,
            Artifact(f".factory/memory/history/{run.id}/later-close", "attachment", b"later body"),
        )
        lifecycle_graph.archive(ledger, "cancelled", "Synthetic terminal run", None)
    settings = shell.home.method / "factory.yaml"
    edited = parse_yaml(settings.read_bytes())
    selected_models = {
        frozen["config"]["profiles"][agent["profile"]]["model"]
        for agent in frozen["graph"]["agents"].values()
    }
    assert "luna" not in selected_models
    edited["models"]["luna"]["id"] = "new-unselected-model"
    settings.write_text(yaml.safe_dump(edited))
    with use_project_store(selected), use_project_locations(selected):
        pid = int(environment.call(resource, "start", detach=True))
    receipt = environment.directory / "receiver.exited"
    eventually(receipt.exists, bool)
    observed = json.loads((environment.directory / "receiver.pid").read_bytes())
    assert observed["pid"] == pid
    assert json.loads(receipt.read_bytes()) == {"exit_code": 0, "session": None}
    with use_project_store(managed):
        assert Ledger(resource).read()["config"]["models"] == frozen["config"]["models"]

    for name in (
        "receiver.py",
        "receiver_commands.py",
        "receiver_driver.py",
        "receiver_lifecycle.py",
        "receiver_prepare.py",
        "receiver_read.py",
        "receiver_records.py",
        "receiver_reviews.py",
        "receiver_transfer.py",
        "observation_stream.py",
        "linux_supervisor.py",
    ):
        installed_module = shell.home.engine / "factory/isolated_runs" / name
        assert installed_module.read_bytes() == Path(receiver.__file__).with_name(name).read_bytes()
    installed_cli = shell.home.engine / "factory/cli.py"
    assert (
        installed_cli.read_bytes()
        == Path(receiver.__file__).parents[1].joinpath("cli.py").read_bytes()
    )

    with use_project_store(selected), use_project_locations(selected):
        before = (environment.directory / "receiver.pid").read_bytes()
        observation = environment.observe(resource)
        assert observation.run_id == run.id
        assert observation.process == "exited"
        assert observation.result is not None
        assert observation.result.outcome == "cancelled"
        assert (environment.directory / "receiver.pid").read_bytes() == before
        run = registry.change(
            run.id,
            lambda item: item.model_copy(
                update={
                    "stage": "archive",
                    "result": observation.result,
                    "journal": observation.journal,
                }
            ),
        )
        environment = Environment(intake.root, run)

        async def collect_closed() -> ClosedJournal:
            request = environment.collection_request(resource, result=observation.result)
            async with environment.collect(resource, request) as output:
                payload = read_collect_header(output.stream, CLOSED_JOURNAL_BYTES)
                assert output.stream.read(1) == b""
                return decode_collect(ClosedJournal, payload, CLOSED_JOURNAL_BYTES)

        closed = asyncio.run(collect_closed())
        isolated_run_history.verify_closed_journal(closed)
        assert closed.source.address.run_id == run.id and closed.result == observation.result
        placement = registry.artifact_checkpoint(closed.source).placement
        control_db = workflow_database_path(intake.root, control=True)
        with use_project_store(managed):
            source_db = workflow_database_path(resource)
        control_file, source_file = control_db.stat(), source_db.stat()
        assert placement.control == (control_file.st_dev, control_file.st_ino)
        assert placement.source == (source_file.st_dev, source_file.st_ino)
        assert not control_db.samefile(source_db)
        assert not placement.same_file

        def ledger_rows() -> list[tuple[str, str, str]]:
            with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute(
                    """SELECT source_id,cursor,payload FROM run_observations
                       WHERE run_id=? AND source_id LIKE 'ledger:%' ORDER BY seq""",
                    (run.id,),
                ).fetchall()

        def visible() -> tuple[int, int, int]:
            with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as reader:
                reader.execute("BEGIN")
                (receipts,) = reader.execute(
                    "SELECT count(*) FROM isolated_runs WHERE run_id=? AND result_id IS NOT NULL",
                    (run.id,),
                ).fetchone()
                (history_count,) = reader.execute(
                    "SELECT count(*) FROM closed_runs WHERE run_id=?", (run.id,)
                ).fetchone()
                (jobs,) = reader.execute(
                    "SELECT count(*) FROM teacher_jobs WHERE incident=?", (run.id,)
                ).fetchone()
            return receipts, history_count, jobs

        capture = history._capture_transfer
        retained: list[int] = []

        async def lose_reply(
            owner: Environment,
            active: Resource,
            opening: CollectRequest,
            target: Path,
            journal: ClosedJournal | None = None,
        ) -> None:
            await capture(owner, active, opening, target, journal)
            if opening.window is not None:
                retained.append(opening.window.start)
                raise OSError("fixture interruption after a retained artifact")

        with (
            # Resume from a singleton retained before grouping was enabled.
            patch.object(history, "ARTIFACT_PAGE_ITEMS", 1),
            patch.object(history, "_capture_transfer", side_effect=lose_reply),
            pytest.raises(OSError, match="after a retained artifact"),
        ):
            asyncio.run(history.prepare_closure(intake.root, run, environment, resource))
        assert retained == [0]
        directory = environment.directory.parent / "terminal-input"
        assert not (directory / "complete.json").exists()
        saved = directory / "artifact-0" / "collect.bin"
        inode = saved.stat().st_ino
        reopened = Registry(intake.root).get(run.id)
        with (
            patch.object(history, "time_left", side_effect=TimeoutError("fixture deadline")),
            pytest.raises(TimeoutError, match="fixture deadline"),
        ):
            asyncio.run(history.prepare_closure(intake.root, reopened, environment, resource))
        assert saved.stat().st_ino == inode
        assert not (directory / "artifact-1").exists()
        assert not (directory / "complete.json").exists()
        assert Registry(intake.root).get(run.id).observer_pending is None
        later = environment.observe(resource).model_copy(update={"last_progress_at": 41.0})
        with (
            patch.object(environment, "observe", return_value=later),
            patch.object(history, "_capture_transfer", wraps=capture) as retry_transfer,
        ):
            asyncio.run(history.prepare_closure(intake.root, reopened, environment, resource))
        assert len(closed.entries) == 3
        retry_transfer.assert_awaited_once()
        retry = retry_transfer.await_args_list[0]
        assert retry.args[2].window == ArtifactRange(
            1, 3, 2, sum(e.descriptor.size for e in closed.entries[1:])
        )
        assert retry.args[4] == closed
        assert saved.stat().st_ino == inode
        missing = directory / "artifact-1"
        held_tail = tmp_path / "held sealed tail"
        missing.rename(held_tail)
        try:
            with pytest.raises(Invalid, match="Unexpected private closure files"):
                with history.open_verified_closure(intake.root, reopened):
                    pytest.fail("An incomplete sealed tail must not open")
            source_before = source_db.stat()
            checkout_before = resource.stat()
            control = Host(intake.root)
            control.tick(Registry(intake.root).get(run.id), 0)
            held = Registry(intake.root).get(run.id)
            assert held.reserved and held.result_id is None and held.finished_at is None
            assert held.operation == "archive" and held.wait_reason == "manual"
            assert held.reason == "Unexpected private closure files"
            assert not held.cleanup_requested and visible() == (0, 0, 0)
            assert history.ready_result(intake.root, run.id) is None
            assert os.path.samestat(source_before, source_db.stat())
            assert os.path.samestat(checkout_before, resource.stat())
        finally:
            held_tail.rename(missing)
        with saved.open("ab") as changed:
            changed.write(b"!")
        with pytest.raises(Invalid, match="Private collect output was replaced"):
            with history.open_verified_closure(intake.root, reopened):
                pytest.fail("A changed retained body must not open")
        directory.rename(tmp_path / "altered transfer in custody")
        asyncio.run(history.prepare_closure(intake.root, reopened, environment, resource))
        with history.open_verified_closure(intake.root, run) as verified:
            assert verified.journal == closed
            assert verified.checkpoint.next_artifact == 0
            if verified.tail is not None:
                assert verified.tail.read(len(b"private body")) == b"private body"
        assert registry.get(run.id).result_id is None
        assert registry.get(run.id).finished_at is None
        other_request = queued.request.model_copy(update={"key": "other-pending"})
        other_id = "run-111111111111"
        registry.submit(
            other_request,
            queued.config_path,
            lambda: queued.model_copy(update={"id": other_id, "request": other_request}),
        )
        first, original_entry = closed.entries[:2]
        shared = replace(
            original_entry.descriptor,
            path=f".factory/memory/history/{other_id}/other-pending",
        )
        assert shared.kind == "attachment" and shared.size == len(b"later body")
        page = ArtifactPage(other_id, ArtifactRange(0, 1), 1, (ArtifactEntry(0, shared),))
        page.validate()
        prefix = ArtifactPage(run.id, ArtifactRange(0, 1), len(closed.entries), (first,))
        prefix.validate()
        with workflow_db.database(intake.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            assert artifacts.stage_page(db, page, BytesIO(b"later body")) == 1
            assert artifacts.stage_page(db, prefix, BytesIO(b"private body")) == 1
        captured_prefix = environment.directory.parent / "terminal-input"
        captured_prefix.rename(tmp_path / "unstaged transfer in custody")
        asyncio.run(history.prepare_closure(intake.root, run, environment, resource))
        assert not (captured_prefix / "artifact-0").exists()
        with history.open_verified_closure(intake.root, run) as verified:
            assert verified.checkpoint.next_artifact == 1
            assert verified.journal == closed
            assert (
                verified.tail is not None
                and verified.tail.read(len(b"later body")) == b"later body"
            )

        def shared_links() -> tuple[int, list[tuple[str, bytes]]]:
            with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as db:
                (count,) = db.execute(
                    "SELECT count(*) FROM artifact_blobs WHERE sha256=?", (shared.sha256,)
                ).fetchone()
                links = db.execute(
                    """SELECT incoming.run_id, blobs.body
                       FROM incoming_artifacts incoming JOIN artifact_blobs blobs USING (sha256)
                       WHERE incoming.sha256 = ? ORDER BY incoming.run_id""",
                    (shared.sha256,),
                ).fetchall()
                return count, links

        assert shared_links() == (1, [(other_id, b"later body")])

        publish = isolated_run_history.accept_closed_journal

        def interrupt(*args: object, **kwargs: object) -> None:
            publish(*args, **kwargs)  # type: ignore[arg-type]
            assert visible() == (0, 0, 0)
            assert Registry(intake.root).get(run.id).public()["result"] is None
            raise RuntimeError("rollback before receipt binding")

        assert visible() == (0, 0, 0)
        assert registry.get(run.id).public()["result"] is None
        assert not review_census.census(intake.root, run.profile_id or "").events
        retained_refs = git_text(intake.root, "for-each-ref", f"refs/factory/runs/{run.id}")
        with patch.object(
            history, "load_config", return_value={"_project": {"data": {"id": "other-profile"}}}
        ):
            with history.open_verified_closure(intake.root, run) as verified:
                with pytest.raises(Invalid, match="project profile changed"):
                    history.accept_result(intake.root, run, verified, environment, resource)
        assert visible() == (0, 0, 0)
        assert registry.get(run.id).reserved
        assert git_text(intake.root, "for-each-ref", f"refs/factory/runs/{run.id}") == retained_refs
        with patch.object(isolated_run_history, "accept_closed_journal", side_effect=interrupt):
            with history.open_verified_closure(intake.root, run) as verified:
                with pytest.raises(RuntimeError, match="rollback before receipt"):
                    history.accept_result(intake.root, run, verified, environment, resource)
        assert visible() == (0, 0, 0)
        assert registry.get(run.id).public()["result"] is None
        assert not review_census.census(intake.root, run.profile_id or "").events

        moved = tmp_path / "original checkout in custody"
        if mode == "worktree":
            assert not placement.same_file
            resource.rename(moved)
            resource.mkdir()
            try:
                with pytest.raises(Invalid, match="checkout was replaced"):
                    with history.open_verified_closure(intake.root, run):
                        pytest.fail("A replacement checkout acquired the original authority")
            finally:
                resource.rmdir()
        try:
            before_commit = Registry(intake.root).get(run.id)
            assert before_commit.result_id is None
            open_result = history.ready_result

            def lose_ack(
                project: Path,
                identifier: str,
                *,
                result_id: str | None = None,
                journal: ClosedJournal | None = None,
                observed: Run | None = None,
            ) -> ResultReceipt | None:
                if result_id is not None:
                    raise RuntimeError("lost acknowledgement after COMMIT")
                return open_result(project, identifier, journal=journal, observed=observed)

            with (
                patch.object(
                    Environment, "reconcile", side_effect=AssertionError("runner contacted")
                ),
                patch.object(history, "ready_result", side_effect=lose_ack),
                pytest.raises(RuntimeError, match="lost acknowledgement after COMMIT"),
            ):
                Host(intake.root).tick(before_commit, 0)
            accepted = Registry(intake.root).get(run.id)
            assert accepted.result_id and accepted.operation == "record-outcome", accepted.reason
            ready = history.ready_result(intake.root, run.id)
            assert ready is not None and ready.result_id == accepted.result_id
            assert ready.evidence.kind == "journal" and ready.evidence.seal == closed.seal
            assert visible() == (1, 1, 0)
            assert accepted.public()["result"] == observation.result.model_dump(mode="json")
            sealed_events = closed.state["events"]
            assert isinstance(sealed_events, list)
            with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as db:
                (next_fact,) = db.execute(
                    "SELECT next_fact FROM isolated_runs WHERE run_id=?", (run.id,)
                ).fetchone()
            rows = ledger_rows()
            assert next_fact == len(rows) == len(sealed_events) > 0
            assert [row[0] for row in rows] == [
                f"ledger:{run.id}:{index}" for index in range(next_fact)
            ]
            assert len({row[1] for row in rows}) == next_fact
            for (source_id, _, payload), event in zip(rows, sealed_events, strict=True):
                assert isinstance(event, dict)
                fact = RunUpdate.model_validate_json(payload)
                assert fact.source_id == source_id and fact.kind == event["event"]
                assert fact.data == {
                    key: value for key, value in event.items() if key in ledger_fields(fact.kind)
                }
            with patch.object(
                history, "load_config", return_value={"_project": {"data": {"id": "other-profile"}}}
            ):
                with pytest.raises(Invalid, match="project profile changed"):
                    history.accept_result(intake.root, before_commit, None, None, None)
                Host(intake.root).tick(accepted, 0)
                assert Registry(intake.root).get(run.id).reserved
            for changed_authority in (
                {"request": run.request.model_copy(update={"task": "wrong-request"})},
                {"start_attempt_id": "b" * 32},
                {"resource_id": str(tmp_path / "foreign")},
            ):
                with pytest.raises(Invalid, match="another request or Runtime attempt"):
                    history.accept_result(
                        intake.root,
                        before_commit.model_copy(update=changed_authority),
                        None,
                        None,
                        None,
                    )
            with pytest.raises(Invalid, match="different closure evidence"):
                history.ready_result(
                    intake.root,
                    run.id,
                    journal=closed.model_copy(
                        update={
                            "source": closed.source.model_copy(update={"generation": "f" * 64}),
                        }
                    ),
                )
            assert [
                event.kind
                for event in review_census.census(intake.root, run.profile_id or "").events
            ] == ["archived"]
            with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as reader:
                before_replay = reader.execute(
                    "SELECT count(*) FROM run_observations WHERE run_id=?", (run.id,)
                ).fetchone()
            captured = environment.directory.parent / "terminal-input"
            moved_capture = tmp_path / "retained transfer in custody"
            captured.rename(moved_capture)
            try:
                assert history.accept_result(intake.root, before_commit, None, None, None) == ready
                assert visible() == (1, 1, 0)
                assert ledger_rows() == rows
                with closing(sqlite3.connect(control_db.as_uri() + "?mode=ro", uri=True)) as reader:
                    assert (
                        reader.execute(
                            "SELECT count(*) FROM run_observations WHERE run_id=?", (run.id,)
                        ).fetchone()
                        == before_replay
                    )
            finally:
                moved_capture.rename(captured)
            payloads = history.terminal_payloads_for_release(intake.root, accepted)
            assert len(payloads) == 2  # One page for both remaining files, then the journal.
            assert payloads[0].path.parent == captured / "artifact-1"
            assert payloads[-1].path.parent == captured / "journal"
            assert all(payload.path.is_file() for payload in payloads)
            original_bytes = payloads[0].path.read_bytes()
            replacement_body = tmp_path / "same bytes new inode"
            replacement_body.write_bytes(original_bytes)
            replacement_body.chmod(0o600)
            assert replacement_body.stat().st_ino != payloads[0].file_identity[1]

            class InterruptedRelease(BaseException):
                pass

            unlink = Host._unlink_terminal_payload

            def interrupt_after_unlink(payload: history.TerminalPayload) -> None:
                unlink(payload)
                raise InterruptedRelease()

            with lock(_lock_path(intake.root)):
                owner = Host(intake.root)
                owner._acquire_owned_session()
                stale = accepted.model_copy(update={"terminal_input_id": "f" * 64})
                with patch.object(owner, "_unlink_terminal_payload") as foreign:
                    assert owner.release_terminal_input(stale)
                foreign.assert_not_called()
                with (
                    patch.object(owner, "_unlink_terminal_payload", side_effect=InterruptedRelease),
                    pytest.raises(InterruptedRelease),
                ):
                    owner.tick(accepted, 0)
                assert history.terminal_payloads_for_release(intake.root, accepted) == payloads
                with (
                    patch.object(
                        owner, "_unlink_terminal_payload", side_effect=interrupt_after_unlink
                    ),
                    pytest.raises(InterruptedRelease),
                ):
                    owner.tick(accepted, 0)
            assert registry.get(run.id).reserved
            assert history.ready_result(intake.root, run.id, result_id=ready.result_id) == ready
            assert history.terminal_payloads_for_release(intake.root, accepted) == payloads[1:]
        finally:
            if moved.exists():
                moved.rename(resource)
    assert not (environment.directory / "journal.sqlite3").exists()
    assert not (resource / ".factory/memory").exists()
    assert not (resource / ".factory/.venv").exists()

    assert binding.local_generation is not None
    old_argv = installed_receiver_command(
        managed,
        binding.local_generation,
        "managed-recover",
        environment.directory,
        binding.worker_scope.model_dump_json() if binding.worker_scope else "{}",
    )
    with shell.launcher.open("a") as file:
        file.write("# different launch generation\n")
    with pytest.raises(Invalid, match="generation changed"):
        call(resource, old_argv, installed=True)
    assert json.loads(receipt.read_bytes()) == {"exit_code": 0, "session": None}
    assert not (resource / ".factory/diagnostics").exists()
    with use_project_store(selected), use_project_locations(selected):
        if mode == "worktree":
            pending_release = registry.get(run.id)
            grant = pending_release.copy_grant
            assert grant is not None
            marker = grant.checkout.git_dir.directory / "factory-copy-owner"
            original_grant = marker.read_bytes()
            resource.rename(moved)
            try:
                with lock(_lock_path(intake.root)):
                    without_checkout = Host(intake.root)
                    without_checkout._acquire_owned_session()
                    without_checkout.tick(pending_release, 0)
                held = registry.get(run.id)
                assert held.reserved and held.finished_at is None
                assert held.result_id == ready.result_id and held.copy_grant == grant
                assert original_grant == marker.read_bytes()
                assert history.ready_result(intake.root, run.id, result_id=ready.result_id) == ready
                assert history.terminal_payloads_for_release(intake.root, held) == ()
                assert all(not item.path.exists() for item in payloads)
            finally:
                moved.rename(resource)
        with lock(_lock_path(intake.root)):
            replacement = Host(intake.root)
            replacement._acquire_owned_session()
            replacement.tick(registry.get(run.id), 0)
        finished = registry.get(run.id)
        assert not finished.reserved and finished.reason is None
        assert history.ready_result(intake.root, run.id, result_id=ready.result_id) == ready
        assert history.terminal_payloads_for_release(intake.root, finished) == ()
        assert all(not item.path.exists() for item in payloads)
        assert all((item.path.parent / "transfer.json").is_file() for item in payloads)
        assert visible() == (1, 1, 0)
        assert shared_links() == (1, [(other_id, b"later body")])
        assert registry.get(other_id).operation == "queue"
        original = payloads[0]
        replacement_body.rename(original.path)
        try:
            assert original.path.stat().st_ino != original.file_identity[1]
            with pytest.raises(Invalid, match="Terminal payload changed"):
                Host._unlink_terminal_payload(original)
            assert original.path.read_bytes() == original_bytes
            assert history.ready_result(intake.root, run.id, result_id=ready.result_id) == ready
        finally:
            original.path.unlink()


def test_shared_protection_requires_the_bound_home_even_with_safe_legacy_dirs(
    tmp_path: Path, installed: Installation
) -> None:
    root = tmp_path / "minimal"
    project_at(root)
    git(root, "init", "-q", "-b", "main")
    locations = attach_project(installed, root)
    with use_project_store(locations), use_project_locations(locations):
        prepare_bound_storage(root, provision=True)
        check_shared_checkout(root)
        assert list((root / ".factory").iterdir()) == [root / ".factory/project.yaml"]
        for name in ("memory", "diagnostics"):
            (root / ".factory" / name).mkdir(mode=0o700)
        home = installed.home.directory
        mode = home.stat().st_mode & 0o777
        home.chmod(0o777)
        try:
            with pytest.raises(Invalid, match="protected directory"):
                check_shared_checkout(root)
        finally:
            home.chmod(mode)


def test_source_linked_receiver_backs_up_its_own_review_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.database.sqlite import sqlite_process_repository
    from factory.processes.records import ProcessRun, ProcessState
    from factory.project.profile_io import fingerprint
    from factory.review.report_versions import origin_identity, versioned_report

    root = tmp_path / "controller"
    project_at(root)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Toy project")
    checkout = tmp_path / "linked project"
    git(root, "worktree", "add", "--detach", str(checkout), "HEAD")
    directory = tmp_path / "receiver"
    binding = Binding(
        run_id="run-000000000001",
        workspace=str(checkout),
        config_path=".factory/factory.yaml",
        mode="worktree",
        task="Fixture",
    )
    atomic_json(directory / "start.json", binding.model_dump(mode="json"))
    workflow = workflow_database_path(checkout)
    workflow.parent.mkdir()
    with closing(sqlite3.connect(workflow)) as db:
        db.execute("CREATE TABLE fixture (id TEXT)")
    snapshot = "a" * 64
    policy = {"grouping": {"max_files": 4}}
    child = ProcessRun(
        run_id="code-review-" + "b" * 28,
        process="code-review",
        subject={
            "workspace": binding.workspace,
            "manifest": {"snapshot_id": snapshot},
            "rules_policy": {**policy, "id": fingerprint(policy)},
        },
        definitions={"code-review": "name: original"},
        handlers={},
        state=ProcessState(phase="review"),
        revision=0,
    )
    with use_environment({CONTROL: str(directory)}):
        sqlite_process_repository.create(checkout, child)
        child.state.facts["final"] = [
            {"result": {"snapshot_id": snapshot, "rules_policy_id": fingerprint(policy)}}
        ]
        sqlite_process_repository.save(checkout, child, "publish", "publish", "qa", {})
    reference, _ = versioned_report(child)
    terminal = Mock(
        return_value={
            "run_id": binding.run_id,
            "workspace": binding.workspace,
            "status": "cancelled",
            "final_review": {"launch": "manual"},
            "events": [
                {
                    "event": "review_linked",
                    "node": "review",
                    "request_id": "original-link",
                    "handoff": child.run_id,
                    "review_origin_id": origin_identity(child),
                    "review_report": reference,
                    "review_snapshot_id": snapshot,
                    "sha256": reference["sha256"],
                }
            ],
        }
    )
    monkeypatch.setattr(receiver_read, "journal", terminal)
    with use_environment({CONTROL: str(directory)}):
        state = cast(State, receiver_read.journal(checkout, binding))
        cuts, documents = isolated_run_history._capture_review(checkout, state, ClosedReadBudget())
    terminal.assert_called_once_with(checkout, binding)
    with closing(sqlite3.connect(":memory:")) as transfer:
        check_layout(transfer, REVIEW_SCHEMA, "fixture Review transfer", initialize=True)
        transfer.commit()
        transfer.execute("BEGIN")
        for document in documents:
            graph_documents.import_document(transfer, document.kind, document.key, document.payload)
        assert review_db.cut_ids(transfer) == cuts
        assert set(cuts) == {child.run_id}
        assert transfer.execute("SELECT count(*) FROM process_runs").fetchone() == (0,)
    assert not review_db.database_path(root).exists()


def test_source_shared_uses_one_physical_workflow_database(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    workflow = workflow_database_path(root)
    workflow.parent.mkdir(parents=True)
    with closing(sqlite3.connect(workflow)) as db:
        db.execute("CREATE TABLE fixture (id TEXT)")

    placement = artifact_placement(root, "run-000000000001", root)
    info = workflow.stat()
    assert placement.control == placement.source == (info.st_dev, info.st_ino)
    assert placement.same_file


def test_search_before_first_proposal_preserves_private_storage(tmp_path: Path) -> None:
    shell = LocalShell(tmp_path / "home", tmp_path)
    intake = Intake(shell.home, tmp_path)
    intake.commit()
    intake.approve()
    project = resolve_project(shell.home, intake.root)
    assert project is not None
    memory = project.control_state / "memory"
    result = subprocess.run(
        ["/bin/sh", str(shell.launcher), "lessons", "search", "cobalt", "--json"],
        cwd=intake.root,
        env=shell.env,
        umask=0o022,
        capture_output=True,
        text=True,
        timeout=25,
        check=True,
    )
    assert json.loads(result.stdout) == []
    assert (memory / "cache/lessons.sqlite3").is_file()
    assert memory.stat().st_mode & 0o777 == 0o700
    assert intake.propose()["id"]
    memory.chmod(0o755)
    assert "protected directory" in intake.propose(code=1)
    assert memory.stat().st_mode & 0o777 == 0o755


def _reader_frames(
    reader: subprocess.Popen[bytes], decoder: ObservationDecoder
) -> Iterator[ObservationFrame]:
    assert reader.stdout is not None
    while chunk := reader.stdout.read(OBSERVATION_CHUNK_BYTES):
        yield from decoder.feed(chunk)
    decoder.finish(reader.wait(timeout=1))


@pytest.mark.usefixtures("exclusive_installed_local_capacity")
def test_installed_follow_observes_deferred_start_and_drains_bound_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    shell = LocalShell(tmp_path / "approved home", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    checkout = tmp_path / "checkout space"
    checkout.mkdir()
    intake = Intake(shell.home, checkout)
    intake.approve()
    proposal = intake.propose()["id"]
    submitted = intake.invoke("submit", "--accept-local-commit", "--task", proposal, "--key", "obs")
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)
    with use_project_store(selected), use_project_locations(selected):
        prepare_bound_storage(intake.root, provision=True)
        registry.admit(lambda _: 1)
        Host(intake.root).tick(registry.get(submitted["id"]), 0)
        run = registry.get(submitted["id"])
        assert run.operation == "startup"
        environment = Environment(intake.root, run)
        resource = environment.reconcile()
        assert isinstance(resource, Path)
        binding = read_binding(environment.directory)
        source = environment.fact_source(resource)
    assert binding.local_generation is not None
    assert binding.worker_scope is not None
    assert run.intake is not None
    scope = binding.worker_scope
    managed = resolve_runtime(selected, resource, run.id)
    ledger = Ledger(resource)
    observe = installed_receiver_command(
        managed, binding.local_generation, "observe", environment.directory, verify_origin=True
    )

    def open_reader(opening: ObservationRequest) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [*observe, *opening.arguments()],
            cwd=resource,
            env=shell.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

    initial = ObservationRequest(source=source, next_fact=0, lease_ms=4_000)
    started_at = time.monotonic()
    with open_reader(initial) as reader:
        frames = _reader_frames(reader, ObservationDecoder(initial))
        assert isinstance(next(frames), ReadyFrame)
        ready_after = time.monotonic() - started_at
        first = next(frames)
        assert isinstance(first, ViewFrame) and first.payload.control.journal is None
        view_after = time.monotonic() - started_at
        assert view_after < 2.5 and reader.poll() is None
        record_property("observation_ready_seconds", ready_after)
        record_property("observation_first_view_seconds", view_after)
        assert not (environment.directory / "receiver.pid").exists()
        lease = Lease(run_id=run.id, dispatch="c" * 32, pool="fixture")
        request_path = environment.directory / "leases" / f"{lease.dispatch}.request"
        atomic_json(request_path, lease.model_dump())
        requested = next(
            frame
            for frame in frames
            if isinstance(frame, ViewFrame) and frame.payload.control.worker_requests
        )
        assert requested.payload.control.worker_requests == [lease]
        assert requested.payload.control.journal is None
        atomic_json(request_path.with_suffix(".granted"), lease.model_dump())
        granted = next(frame for frame in frames if isinstance(frame, ViewFrame))
        assert granted.payload.control.worker_requests == []
        assert granted.payload.control.journal is None
        with (
            use_project_store(managed),
            use_project_locations(managed),
            use_environment({CONTROL: str(environment.directory)}),
        ):
            config = load_config(control_config_path(resource, run.config_path))
            graph = load_run_intake(resource, run.config_path, run.intake)
            state = ledger.init(graph, config, managed_intake_sha256=run.intake.graph_sha256)
        started = next(
            frame
            for frame in frames
            if isinstance(frame, ViewFrame) and frame.payload.control.journal_status is not None
        )
        assert started.payload.control.journal_status is not None
        assert started.payload.artifact_head == 0
        beginning = next(frame for frame in frames if isinstance(frame, PageFrame))
        assert (beginning.payload.start, beginning.payload.end) == (0, len(state["events"]))
        tail = list(frames)
        assert isinstance(tail[-1], EndFrame)
        assert tail[-1].payload.sent_until == beginning.payload.end
        assert reader.stderr is not None and reader.stderr.read() == b""

    resumed = initial.model_copy(update={"next_fact": beginning.payload.end})
    resumed_at = time.monotonic()
    with open_reader(resumed) as reader:
        frames = _reader_frames(reader, ObservationDecoder(resumed))
        assert isinstance(next(frames), ReadyFrame)
        record_property("observation_resumed_ready_seconds", time.monotonic() - resumed_at)
        before_artifact = next(frames)
        resumed_view = time.monotonic() - resumed_at
        assert resumed_view < 2.5 and reader.poll() is None
        record_property("observation_resumed_view_seconds", resumed_view)
        assert isinstance(before_artifact, ViewFrame)
        assert before_artifact.payload.artifact_head == 0
        assert (
            before_artifact.payload.control.journal_status == started.payload.control.journal_status
        )
        with use_project_store(managed), use_project_locations(managed):
            ledger.runs.store_artifact(
                resource,
                run.id,
                Artifact(
                    f".factory/memory/history/{run.id}/private", "attachment", b"private-body"
                ),
            )
            assert ledger.read() == state
        for frame in frames:
            assert not isinstance(frame, PageFrame | EndFrame)
            if isinstance(frame, ViewFrame) and frame.payload.artifact_head == 1:
                assert (
                    frame.payload.control.journal_status == started.payload.control.journal_status
                )
                break
        else:
            pytest.fail("Observation did not report the artifact-only commit")

        with use_project_store(managed), use_project_locations(managed):
            state["events"].extend(
                {
                    "at": float(index),
                    "event": "task_checkout_reserved",
                    "task": "метка",
                    "reason": "description",
                    "authorization": "private-auth-marker",
                }
                for index in range(FACT_PAGE_LIMIT * 2 + 1)
            )
            ledger.runs.save_progress(resource, state, ())
        remaining = list(frames)
        assert reader.stderr is not None and reader.stderr.read() == b""
    pages = [frame.payload for frame in remaining if isinstance(frame, PageFrame)]
    assert [page.start for page in pages] == [
        beginning.payload.end + offset for offset in (0, 64, 128)
    ]
    assert pages[-1].end == len(state["events"])
    assert len(pages[0].facts) == FACT_PAGE_LIMIT
    assert all("private-" not in frame.model_dump_json() for frame in remaining)
    assert isinstance(remaining[-1], EndFrame)
    assert remaining[-1].payload.sent_until == len(state["events"])
    assert not (environment.directory / "receiver.pid").exists()
    assert not (environment.directory / "stop.json").exists()

    stale = initial.model_copy(
        update={
            "source": source.model_copy(
                update={
                    "start_attempt_id": "0" * 32,
                }
            )
        }
    )

    def refused_before_ready(request: ObservationRequest) -> None:
        refused = subprocess.run(
            [*observe, *request.arguments()],
            cwd=resource,
            env=shell.env,
            capture_output=True,
            check=False,
            timeout=5,
        )
        assert (refused.returncode, refused.stdout, refused.stderr) == (
            1,
            b"",
            b"observation-binding\n",
        )

    refused_before_ready(stale)
    # The checkout grant selects a candidate. It cannot replace the Runtime binding.
    record = managed.state_home / "binding.json"
    original = record.read_bytes()
    try:
        atomic_json(record, {**json.loads(original), "run_id": "run-000000000000"})
        refused_before_ready(resumed)
    finally:
        record.write_bytes(original)

    # These committed facts are larger than a local stdout pipe. Keep the read end
    # open, read the initial frames and first page, and leave the tail undrained.
    with use_project_store(managed), use_project_locations(managed):
        pressure = ledger.read()
        pressure["events"].extend(
            {"at": float(index), "event": "task_checkout_reserved", "task": "Ю" * 4_000}
            for index in range(100)
        )
        ledger.runs.save_progress(resource, pressure, ())
        with closing(sqlite3.connect(workflow_database_path(resource))) as db:
            assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    stalled = initial.model_copy(update={"next_fact": len(state["events"])})
    opened_at = time.monotonic()
    with open_reader(stalled) as reader:
        frames = _reader_frames(reader, ObservationDecoder(stalled))
        assert isinstance(next(frames), ReadyFrame)
        assert isinstance(next(frames), ViewFrame)
        assert isinstance(next(frames), PageFrame)
        time.sleep(0.1)
        assert reader.poll() is None

        wrote_at = time.monotonic()
        with use_project_store(managed), use_project_locations(managed):
            current = ledger.read()
            ledger.save(current, "poll")
        record_property("observation_held_sqlite_write_seconds", time.monotonic() - wrote_at)
        # The stop is a separate invocation through the installed receiver, and
        # its marker and verified terminal state must arrive while stdout is held.
        command = installed_receiver_command(
            managed,
            binding.local_generation,
            "stop",
            environment.directory,
            "fixture stop",
            scope.model_dump_json(),
        )
        stopped = subprocess.run(
            command, cwd=resource, env=shell.env, capture_output=True, check=False, timeout=5
        )
        assert stopped.returncode == 0, stopped.stderr
        assert reader.poll() is None
        record_property("observation_held_stop_from_open_seconds", time.monotonic() - opened_at)
        assert json.loads((environment.directory / "stop.json").read_bytes()) == {
            "reason": "fixture stop",
        }
        assert json.loads(stopped.stdout)["result"]["outcome"] == "cancelled"
        assert reader.wait(timeout=5) == -signal.SIGALRM
        record_property("observation_hard_exit_from_open_seconds", time.monotonic() - opened_at)
        assert reader.stderr is not None and reader.stderr.read() == b""
    with use_project_store(managed), use_project_locations(managed):
        assert ledger.read()["status"] == "cancelled"
