"""Run competing SQLite admission and component activation in separate processes."""

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

import pytest
import yaml

from factory.database.provider import current_database
from factory.database.sqlite.adapter import use_project_store
from factory.integrations import graphify
from factory.integrations.acpx import client_path
from factory.integrations.cli import operation
from factory.integrations.contracts import Backend, Card
from factory.integrations.service import Component
from factory.isolated_runs.host import wake
from factory.locations import Installation, ProjectLocations, attach_project
from factory.maintenance import MaintenanceBlocked, activation, blockers, environment_use, identity
from factory.paths import FACTORY_ROOT
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.project.profile_io import use_project_locations
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.integrations.test_shared_tools import installed as installed
from tests.factory.integrations.test_shared_tools import projects as projects
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git

pytestmark = pytest.mark.level("integration")

RESERVE = """
import sys
from pathlib import Path
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import Base, Request, Run
from factory.isolated_runs.host import wake
from factory.locations import Installation, resolve_project
from factory.runtime.workflow_core import digest

home, root, graph, witness = map(Path, sys.argv[1:])
selected = Installation.installed(home, cli_file=home / "engine/factory/cli.py")
location = resolve_project(selected, root)
assert location is not None
request = Request(key="durable", task="fixture")
definition = graph.read_text()
run = Run(id="run-000000000002", request=request, definition=definition,
          definition_sha256=digest(definition.encode()), config_path="factory.yaml",
          mode="worktree", stage="queued", created_at=2,
          base=Base(commit="a" * 40, branch="main"))

def register():
    print(witness.read_text().strip(), flush=True)
    return run

with use_project_store(location):
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "grant"
    print("claiming", flush=True)
    saved = Registry(root).submit(request, "factory.yaml", register)
    print(saved.id, flush=True)
"""


@contextmanager
def claimant(project: ProjectLocations, witness: Path) -> Iterator[tuple[IO[str], IO[str]]]:
    args = (
        str(project.installation.home.directory),
        str(project.workspace.root.directory),
        str(FACTORY_ROOT / "graphs/isolated-run.yaml"),
        str(witness),
    )
    with subprocess.Popen(
        [sys.executable, "-EsB", "-c", RESERVE, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            assert child.stdout.readline() == "ready\n"
            yield child.stdin, child.stdout
            assert child.wait(timeout=10) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


def package(target: Card, path: Path, witness: str) -> None:
    version = target.source.version
    entry = client_path(path)
    entry.parent.mkdir(parents=True)
    implementation = path / "node_modules/acpx"
    implementation.mkdir()
    (implementation / "package.json").write_text(json.dumps({"name": "acpx", "version": version}))
    executable = implementation / "cli"
    executable.write_text(f"#!/bin/sh\nprintf '%s\\n' {version}\n")
    executable.chmod(0o755)
    entry.symlink_to("../acpx/cli")
    (implementation / "witness").write_text(witness)


@pytest.mark.skipif(os.name != "posix", reason="Source environments use POSIX file leases")
def test_prepared_read_only_environment_still_excludes_replacement(tmp_path: Path) -> None:
    with environment_use(tmp_path, source=True, replacing=True):
        pass
    lock = tmp_path / "memory/.environment.use.lock"
    lock.chmod(0o400)
    try:
        with environment_use(tmp_path, source=True), environment_use(tmp_path, source=True):
            lock.chmod(0o600)
            with (
                pytest.raises(MaintenanceBlocked, match="environment"),
                environment_use(tmp_path, source=True, replacing=True),
            ):
                pytest.fail("Replaced an environment in use")
    finally:
        lock.chmod(0o600)
    with environment_use(tmp_path, source=True, replacing=True):
        pass


@pytest.mark.skipif(os.name != "posix", reason="Local activation uses POSIX file leases")
@pytest.mark.parametrize("admit_first", [True, False])
def test_component_activation_orders_a_cross_project_grant(
    installed: Installation, projects: tuple[ProjectLocations, ProjectLocations], admit_first: bool
) -> None:
    first, second = projects
    root = first.workspace.root.directory
    next_witness = "original"

    def stage(_project: Path, _pinned: Card, target: Card, stage: Path) -> tuple[()]:
        package(target, stage, next_witness)
        return ()

    component = Component(root, "acpx", Backend(stage, lambda *_: {}), installed)
    marker = component.installed / "node_modules/acpx/witness"
    repo = current_database().processes
    with use_project_store(first):
        draft = engine.start(root, "planning", "existing-draft", {}, installed.method / "graphs")
        paused = engine.change(
            root,
            "planning",
            draft.run_id,
            "pause",
            "paused",
            {},
            lambda item, _: {"pause": _pause(item)},
        )
        assert paused == {"pause": "controlled"}
        assert (
            operation(component, "install", target=None, token=None, dry_run=False)["status"]
            == "installed"
        )
        resumed = engine.change(
            root,
            "planning",
            draft.run_id,
            "resume",
            "resume",
            {},
            lambda item, _: {"pause": _pause(item, resume=True)},
        )
        assert resumed == {"pause": None}
        saved = repo.get(root, draft.run_id)
        assert saved.handlers == draft.handlers and saved.definitions == draft.definitions

    next_witness = "replacement"
    settings = installed.method / "factory.yaml"
    config = yaml.safe_load(settings.read_bytes())
    config["models"]["terra"]["adapter"] = "opencode"
    settings.write_text(yaml.safe_dump(config))
    receipt = component.installed / ".installation.json"
    original = {path: path.read_bytes() for path in (marker, receipt)}
    with claimant(second, marker) as (go, response):

        def start_claim() -> None:
            go.write("grant\n")
            go.flush()
            assert response.readline() == "claiming\n"

        def confirm(name: str) -> None:
            assert response.readline() == name + "\n"
            assert response.readline() == "run-000000000002\n"

        def stage_after_grant(project: Path, pinned: Card, target: Card, path: Path) -> tuple[()]:
            if admit_first:
                start_claim()
                confirm("original")
            return stage(project, pinned, target, path)

        def check(_project: Path, _card: Card, path: Path) -> dict[str, str]:
            if not admit_first and (path / "node_modules/acpx/witness").read_text() == next_witness:
                start_claim()
            return {}

        changing = Component(root, "acpx", Backend(stage_after_grant, check), installed)
        result = operation(changing, "repair", target=None, token=None, dry_run=False)
        if admit_first:
            assert result["code"] == "integration_active_run"
            assert result["blockers"][0]["project"] == second.project.local_id
            assert {path: path.read_bytes() for path in original} == original
        else:
            assert result["status"] == "installed"
            confirm("replacement")
            assert marker.read_text() == "replacement"

    preview = operation(component, "repair", target=None, token=None, dry_run=True)
    assert preview["status"] == "preview"
    assert preview["blockers"][0]["id"] == "run-000000000002"
    busy = blockers(installed, frozenset({"acpx"}))
    assert [(item.project, item.id) for item in busy] == [
        (second.project.local_id, "run-000000000002")
    ]
    with pytest.raises(MaintenanceBlocked, match="run-000000000002"):
        with activation(installed, frozenset({"acpx"}), (marker,), identity((marker,))):
            pytest.fail("queued client use was replaced")


def _pause(item: ProcessRun, *, resume: bool = False) -> str | None:
    item.state.paused = None if resume else "controlled"
    return item.state.paused


def test_paused_implement_pins_engine_until_closed(
    installed: Installation, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    git(fixture.root, "init", "-q", "-b", "main")
    binding = attach_project(installed, fixture.root)
    with use_project_store(binding):
        run = fixture.init()["run_id"]
        fixture.ledger.set_paused("controlled pause")
    sentinel = installed.engine / "factory/cli.py"
    before = sentinel.read_bytes()
    with pytest.raises(MaintenanceBlocked, match=run):
        with activation(installed, frozenset({"engine"}), (sentinel,), identity((sentinel,))):
            pytest.fail("paused Implement engine was replaced")
    assert sentinel.read_bytes() == before
    with use_project_store(binding):
        fixture.ledger.set_paused(None)
        assert fixture.ledger.read()["run_id"] == run
        fixture.ledger.archive("cancelled", "Controlled close")
    with activation(installed, frozenset({"engine"}), (sentinel,), identity((sentinel,))):
        assert sentinel.read_bytes() == before


def test_planning_intake_holds_admission_through_durable_create(
    installed: Installation,
    projects: tuple[ProjectLocations, ProjectLocations],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, second = projects
    root = second.workspace.root.directory
    marker = installed.engine / "factory/cli.py"
    previous = marker.read_bytes()
    original = current_database().processes.create
    base_handlers = engine.handlers
    attempted = False

    def handlers() -> dict[str, str]:
        return {**base_handlers(), "fixture-handler": digest(marker.read_bytes())}

    def create(workspace: Path, run: ProcessRun) -> ProcessRun:
        nonlocal attempted
        with pytest.raises(Invalid, match="Activation cannot run within reservation admission"):
            with activation(installed, frozenset({"engine"}), (marker,), identity((marker,))):
                marker.write_bytes(previous + b"\n# incompatible generation")
        attempted = True
        return original(workspace, run)

    monkeypatch.setattr(engine, "handlers", handlers)
    monkeypatch.setattr(current_database().processes, "create", create)
    with use_project_store(second):
        run = engine.start(root, "planning", "late-capture", {}, installed.method / "graphs")
    assert attempted
    assert marker.read_bytes() == previous
    assert run.handlers["fixture-handler"] == digest(previous)
    assert engine.status(run)["action"] != "restore_handlers"


def fake_factory_python(home: Path) -> None:
    python = home / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (home / ".venv/pyvenv.cfg").write_text("synthetic launcher fixture\n")


def waiting_child(path: Path, witness: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"#!/bin/sh\n: > {shlex.quote(str(witness))}\nexec /bin/sleep 30\n", encoding="utf-8"
    )
    path.chmod(0o755)


def await_child(child: subprocess.Popen[bytes], witness: Path) -> None:
    deadline = time.monotonic() + 5
    while not witness.exists():
        assert child.poll() is None and time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.skipif(os.name != "posix", reason="Local activation uses POSIX file leases")
def test_host_wake_transfers_lease_before_the_receiver_registers(
    installed: Installation, projects: tuple[ProjectLocations, ProjectLocations]
) -> None:
    _, second = projects
    home = installed.home.directory
    fake_factory_python(home)
    launcher, witness = home / "bin/factory", home / "pending-host"
    waiting_child(launcher, witness)
    child: subprocess.Popen[bytes] | None = None

    def start(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        nonlocal child
        child = subprocess.Popen(*args, **kwargs)
        return child

    try:
        with use_project_locations(second), use_project_store(second):
            wake(second.workspace.root.directory, start=start)
        assert child is not None
        await_child(child, witness)
        assert not (second.control_state / "memory/isolated-runs/host.lock").exists()
        marker = installed.engine / "factory/cli.py"
        with pytest.raises(MaintenanceBlocked, match="environment"):
            with activation(installed, frozenset({"engine"}), (marker,), identity((marker,))):
                pytest.fail("engine was replaced before Host could acquire its own lease")
    finally:
        if child is not None:
            child.terminate()
            child.wait(timeout=5)
    with activation(installed, frozenset({"engine"}), (marker,), identity((marker,))):
        pass


@pytest.mark.skipif(os.name != "posix", reason="Shared Graphify uses POSIX launchers")
@pytest.mark.parametrize("entry", ["graphify", "python"])
def test_shared_graphify_entry_points_pin_the_active_component(
    installed: Installation, entry: str
) -> None:
    home = installed.home.directory
    fake_factory_python(home)
    directory = home / "integrations/graphify/installed"
    (directory / "bin").mkdir(parents=True)
    witness = home / "graphify-child"
    raw = directory / "venv/bin" / entry
    waiting_child(raw, witness)
    graphify.protect_launchers(directory, directory)
    launcher = directory / "bin" / entry
    with subprocess.Popen([str(launcher), "--controlled"]) as child:
        try:
            await_child(child, witness)
            previous = raw.read_bytes()
            with pytest.raises(MaintenanceBlocked, match="graphify"):
                with activation(installed, frozenset({"graphify"}), (raw,), identity((raw,))):
                    pytest.fail("Graphify changed during use")
            assert raw.read_bytes() == previous
        finally:
            child.terminate()
            child.wait(timeout=5)
    with activation(installed, frozenset({"graphify"}), (raw,), identity((raw,))):
        pass
