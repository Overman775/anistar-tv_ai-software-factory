"""Shared binaries keep the installation pin and the selected checkout's policy."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from factory import cli, ocr
from factory.adapters.acpx_adapter import build_command, doctor
from factory.database.sqlite.adapter import use_project_store
from factory.integrations import acpx, graphify, visibility
from factory.integrations.cli import REJECTED_STATUSES, component_result
from factory.integrations.contracts import load_card
from factory.integrations.files import RECEIPT
from factory.locations import Installation, ProjectLocations, attach_project
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import use_project_locations
from factory.runtime.contracts import Config, State
from factory.runtime.observability.acpx_usage import _session_command
from tests import python_client
from tests.factory.integrations.test_install_home import download as download
from tests.factory.integrations.test_install_home import execute
from tests.factory.integrations.test_install_home import offline as offline
from tests.factory.project.test_local_config import installed as installed
from tests.factory.test_locations import git
from tests.ocr_fixture import source as ocr_source

pytestmark = pytest.mark.level("integration")


@pytest.fixture
def projects(installed: Installation, tmp_path: Path) -> tuple[ProjectLocations, ProjectLocations]:
    shutil.copytree(
        FACTORY_ROOT / "integrations",
        installed.method / "integrations",
        ignore=shutil.ignore_patterns("installed", "__pycache__"),
    )

    return attach_checkouts(installed, tmp_path)


def attach_checkouts(
    installed: Installation, directory: Path
) -> tuple[ProjectLocations, ProjectLocations]:
    def attach(name: str) -> ProjectLocations:
        root = directory / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        return attach_project(installed, root)

    return attach("project A"), attach("project B")


def test_installed_client_reuses_a_checked_package_and_preserves_b_settings(
    installed: Installation,
    projects: tuple[ProjectLocations, ProjectLocations],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second = projects
    a, b = (loc.workspace.root.directory for loc in projects)
    card_path = installed.method / "integrations/acpx/integration.yaml"
    version = load_card(card_path).source.version
    assert version is not None
    directory = installed.home.directory / acpx.CLIENT_DIRECTORY
    downloads: list[str] = []

    run_client = acpx.run_client

    def offline_npm(argv: list[str], cwd: Path, env: dict[str, str], operation: str) -> str:
        if operation != "installation":
            return run_client(argv, cwd, env, operation)
        assert argv[-1] == f"acpx@{version}"
        assert "--ignore-scripts" in argv
        assert "--save-exact" in argv
        destination = Path(argv[argv.index("--prefix") + 1])
        downloads.append(argv[-1].removeprefix("acpx@"))
        client = acpx.client_path(destination)
        client.parent.mkdir(parents=True)
        package = destination / "node_modules/acpx"
        package.mkdir()
        (package / "module.js").write_text("export const banner = 'original';")
        (package / "package.json").write_text(json.dumps({"name": "acpx", "version": version}))
        executable = package / "cli"
        executable.write_text(
            python_client(
                "import json, os, pathlib, sys\n"
                f"if sys.argv[1:] == ['--version']: print({version!r})\n"
                "else: print(json.dumps([os.getcwd(), sys.argv[1:], "
                "json.loads(pathlib.Path('.acpxrc.json').read_text())]))\n"
            )
        )
        executable.chmod(0o755)
        client.symlink_to("../acpx/cli")
        return ""

    discovery = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, **kw: sys.executable if name in {"npm", "node"} else discovery(name, **kw),
    )
    monkeypatch.setattr(acpx, "run_client", offline_npm)
    monkeypatch.setattr(cli, "__file__", str(installed.engine / "factory/cli.py"))
    legacy = a / ".factory/factory.yaml"
    legacy.parent.mkdir()
    legacy.write_text(f"acpx:\n  command: {acpx.LEGACY_COMMAND}\n")
    transport_a = a / ".acpxrc.json"
    transport_a.write_text('{"agents":{"only-a":{"argv":["private-a"]}}}')
    app_b = b / ".factory/project.yaml"
    app_b.parent.mkdir()
    app_b.write_text("factory: current\nid: project-b\n")
    bridge = b / "tool"
    bridge.write_text("#!/bin/sh\nexit 0\n")
    bridge.chmod(0o755)

    for checkout, install_status in ((a, "installed"), (b, "reused")):
        monkeypatch.chdir(checkout)
        assert (
            cli.main(
                ["integrations", "install", "acpx", "--json"],
                installation_home=installed.home.directory,
            )
            == 0
        )
        row = json.loads(capsys.readouterr().out)["components"][0]
        assert row["status"] == install_status
        assert Path(row["path"]) == acpx.client_path(directory)
        assert downloads == [version]
    executable = acpx.client_path(directory)
    assert transport_a.read_text() == '{"agents":{"only-a":{"argv":["private-a"]}}}'
    assert acpx.CLIENT_COMMAND in legacy.read_text()
    assert app_b.read_text() == "factory: current\nid: project-b\n"
    assert not (b / ".factory/integrations").exists()
    assert not (b / ".acpxrc.json").exists()

    settings = installed.method / "factory.yaml"
    settings.write_text(settings.read_text().replace("command: zcode-acp", "command: ./tool"))

    def installed_acpx(*args: str) -> tuple[int, dict[str, object]]:
        status = cli.main(
            ["acpx", "--workspace", str(b), *args, "--json"],
            installation_home=installed.home.directory,
        )
        result = json.loads(capsys.readouterr().out)
        return status, result

    monkeypatch.chdir(a)
    status, reply = installed_acpx("doctor", "--connection", "zcode")
    assert status == 0, reply
    assert reply["acpx"] == str(executable)
    assert reply["connections"] == {"zcode": str(bridge)}
    assert reply["live_handshake"] == "NOT_RUN"
    status, reply = installed_acpx("setup", "zcode", "--dry-run")
    assert status == 0 and reply["would_write"] is True, reply
    registry_path = b / ".acpxrc.json"
    assert not registry_path.exists()
    status, reply = installed_acpx("setup", "zcode")
    assert status == 0 and reply["path"] == str(registry_path), reply
    status, reply = installed_acpx("setup", "zcode")
    assert status == 0 and reply["path"] == str(registry_path), reply
    assert installed_acpx("--config", str(legacy), "doctor")[0] == 1
    assert installed_acpx("prepare", "other")[0] == 1
    assert installed_acpx("run", "other", "show", "--dispatch", "unused")[0] == 1
    assert not (b / ".factory/memory").exists()

    asset = directory / "node_modules/acpx/module.js"
    asset.write_text("export const banner = 'changed';")
    status, reply = installed_acpx("doctor", "--connection", "zcode")
    assert status == 1 and str(asset) in str(reply), reply
    registry_bytes = registry_path.read_bytes()
    status, reply = installed_acpx("setup", "zcode")
    assert status == 1 and str(asset) in str(reply), reply
    assert registry_bytes == registry_path.read_bytes()
    asset.write_text("export const banner = 'original';")

    config = cast(
        Config,
        {
            "_path": str(installed.method / "factory.yaml"),
            "acpx": {
                "command": acpx.CLIENT_COMMAND,
                "connections": {"zcode": {"command": "./tool", "permissions": "approve-reads"}},
            },
            "profiles": {"selected": {"model": "one", "connection": "zcode", "harness": "test"}},
            "models": {"one": {"id": "test-model"}},
        },
    )
    state = cast(
        State,
        {
            "config": config,
            "workspace": str(b),
            "graph": {
                "nodes": [{"id": "work", "agent": "author"}],
                "agents": {"author": {"profile": "selected"}},
            },
            "sessions": {"author": {"session": "b-session"}},
        },
    )
    # Only the assignment identity is simulated. The launcher and selected executable run for real.
    from factory.adapters import acpx_adapter

    monkeypatch.setattr(
        acpx_adapter,
        "assignment",
        lambda *_: (
            state["graph"]["nodes"][0],
            config["profiles"]["selected"],
            config["acpx"]["connections"]["zcode"],
            "b-session",
        ),
    )
    original = executable.read_bytes()
    with use_project_locations(second), use_project_store(second):
        assert doctor(config)["acpx"] == str(executable)
        command = build_command(state, "work", "show")
        run = subprocess.run(command, cwd=b, capture_output=True, text=True, check=True)
        cwd, arguments, registry = json.loads(run.stdout)
        assert Path(cwd) == b
        assert arguments[arguments.index("--cwd") + 1] == str(b)
        assert "--approve-reads" in arguments
        assert registry == {"agents": {"zcode": {"argv": [str(bridge), "server"]}}}
        assert _session_command(command, "show", config) == (
            str(b),
            "zcode",
            "b-session",
            str(executable),
        )
        assert _session_command(["/wrong/client", *command[1:]], "show", config) == (
            str(b),
            "zcode",
            "b-session",
            None,
        )

        executable.write_bytes(b"corrupt")
        assert "differs" in doctor(config)["errors"]["acpx"]
        result = component_result(b, "acpx", acpx.ACPX, "repair", None, None, False)
        assert result["status"] == "confirmation_required"
        assert result["changes"] == ["installed/node_modules/acpx/cli"]
        repaired = component_result(
            b, "acpx", acpx.ACPX, "repair", None, result["confirmation"], False
        )
        assert repaired["status"] == "installed", repaired
        assert executable.read_bytes() == original
        assert doctor(config)["acpx"] == str(executable)

        foreign = directory / "user-file"
        foreign.write_bytes(b"owned by user")
        blocked = component_result(b, "acpx", acpx.ACPX, "repair", None, None, False)
        assert blocked["code"] == "integration_unowned", blocked
        assert foreign.read_bytes() == b"owned by user"
        foreign.unlink()
        receipt = directory / RECEIPT
        raw = json.loads(receipt.read_bytes())
        raw["source"]["version"] = "0.0.1"
        receipt.write_text(json.dumps(raw))
        assert "differs from the pin" in doctor(config)["errors"]["acpx"]
        receipt.unlink()
        receipt.symlink_to(transport_a)
        blocked = component_result(b, "acpx", acpx.ACPX, "repair", None, None, False)
        assert blocked["code"] == "integration_path", blocked
        assert receipt.is_symlink()
        assert transport_a.read_text() == '{"agents":{"only-a":{"argv":["private-a"]}}}'
    assert not first.control_state.samefile(second.control_state)


def test_shared_ocr_uses_only_the_engine_pin(
    installed: Installation,
    projects: tuple[ProjectLocations, ProjectLocations],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = ocr_source()
    manifest = installed.engine / "factory/ocr-release.json"
    # The offline checker supplies a fake binary and its matching release manifest.
    shutil.copy2(source.with_name("release.json"), manifest)
    release = ocr.read_release(manifest)
    card_path = installed.method / "integrations/ocr/integration.yaml"
    card_path.write_text(
        "source:\n  repository: https://github.com/alibaba/open-code-review\n"
        f"  version: {release.version}\n  commit: {release.commit}\n"
    )
    staged = []

    def stage(pinned: ocr.OcrRelease, destination: Path) -> None:
        assert pinned == release
        staged.append(pinned)
        shutil.copy2(source, destination / source.name)
        shutil.copy2(source.with_name("release.json"), destination / "release.json")

    monkeypatch.setattr(ocr, "stage_release", stage)
    monkeypatch.setattr(cli, "__file__", str(installed.engine / "factory/cli.py"))
    for project in projects:
        root = project.workspace.root.directory
        monkeypatch.chdir(root)
        assert (
            cli.main(["ocr", "install", "--json"], installation_home=installed.home.directory) == 0
        )
        capsys.readouterr()
    assert staged == [release]
    first, second = projects
    with use_project_locations(first):
        binary = ocr.resolve_ocr(first.workspace.root.directory)
    with use_project_locations(second):
        root = second.workspace.root.directory
        assert ocr.resolve_ocr(root) == binary
        binary.path.with_name("release.json").write_text(
            release.model_copy(update={"commit": "a" * 40}).model_dump_json()
        )
        with pytest.raises(ocr.OcrError, match="differs from the engine pin"):
            ocr.resolve_ocr(root)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="Requires Bash")
def test_graphify_link_keeps_checkout_and_rejects_foreign_hook(
    offline: tuple[Path, Path, dict[str, str], Path], tmp_path: Path
) -> None:
    launcher, home, env, asset = offline
    execute(launcher, env, "install", "--ocr-asset", str(asset))
    installed = Installation.installed(
        home / ".factory", cli_file=home / ".factory/engine/factory/cli.py"
    )
    first, second = attach_checkouts(installed, tmp_path)
    project_a, project_b = (loc.workspace.root.directory for loc in (first, second))
    shared = installed.home.directory / "integrations/graphify/installed"
    skill = graphify.skill_directory(shared)
    skill.mkdir(parents=True)
    hook = installed.method / "integrations/graphify/hooks/bind_skill.py"
    runpy.run_path(str(hook))["write_project_env"](shared, shared)
    (skill / "SKILL.md").write_text("# Fixture")
    for binary in (graphify.launcher_path(shared), graphify.shared_python_path(shared)):
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('#!/bin/sh\nprintf "%s\n" "$PWD"\n')
        binary.chmod(0o755)
    card = load_card(installed.method / "integrations/graphify/integration.yaml")

    def invoke(discovery: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                "-c",
                '. "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?; "$GRAPHIFY_CLI"',
            ],
            cwd=cwd,
            env={**env, "GRAPHIFY_SKILL_FILE": str(discovery / "SKILL.md")},
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    for location in (first, second):
        root = location.workspace.root.directory
        with use_project_locations(location), use_project_store(location):
            visibility.sync(root, "graphify", card, skill)
        discovery = root / ".agents/skills/graphify"
        subdirectory = root / "nested"
        subdirectory.mkdir()
        run = invoke(discovery, subdirectory)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert run.stdout.strip() == str(root)

    discovery = project_b / ".agents/skills/graphify"
    wrong_checkout = invoke(discovery, project_a)
    assert wrong_checkout.returncode == 1
    assert not wrong_checkout.stdout
    assert "Use the Graphify skill from its own checkout" in wrong_checkout.stderr

    substitute = discovery.with_name("replacement")
    substitute.symlink_to(os.readlink(discovery), target_is_directory=True)
    substitute.replace(discovery)
    unowned = invoke(discovery, project_b)
    assert unowned.returncode == 1
    assert not unowned.stdout
    assert "Graphify discovery link is not owned by this checkout" in unowned.stderr

    foreign = project_b / ".factory/integrations/graphify"
    (foreign / "hooks").mkdir(parents=True)
    (foreign / "integration.yaml").write_text(
        "source: {package: graphifyy, version: v99}\nhooks: {install: hooks/local.py}\n"
    )
    (foreign / "hooks/local.py").write_text("raise RuntimeError('Must never run')")
    with use_project_locations(second), use_project_store(second):
        result = component_result(
            project_b, "graphify", graphify.GRAPHIFY, "install", None, None, True
        )
        assert result["status"] in REJECTED_STATUSES
        assert result["code"] == "integration_hook_foreign", result
    assert first.workspace.root.directory == project_a
