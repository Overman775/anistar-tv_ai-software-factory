"""Exercise first use via the downloaded and installed launchers."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from devtools.subject import runtime_wheelhouse
from factory.ocr import installed_directory
from factory.paths import TOOLS


@pytest.fixture
def download(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("Installed Local requires macOS or Linux")
    root = tmp_path.resolve()
    home = root / "empty home кириллица"
    home.mkdir(mode=0o750)
    # Read only the issued distribution. The other env values are disposable.
    launcher = TOOLS / "bin/cli"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "FACTORY_SETUP_PYTHON": str(Path(sys.executable).resolve(strict=True)),
        "PIP_NO_INDEX": "1",
    }
    return launcher, home, env


def execute(
    launcher: Path, env: dict[str, str], *args: str, passes: bool = True, umask: int = -1
) -> tuple[dict[str, object], str]:
    completed = subprocess.run(
        [str(launcher), *args, "--json"],
        cwd=env["HOME"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
        umask=umask,
    )
    assert (completed.returncode == 0) is passes, (completed.stdout, completed.stderr)
    return json.loads(completed.stdout), completed.stderr


@pytest.mark.level("integration")
def test_preview_and_help_before_first_install(download: tuple[Path, Path, dict[str, str]]) -> None:
    launcher, home, env = download
    help_doc, _ = execute(launcher, env, "install", "--help")
    assert help_doc["commands"][0]["path"] == ["install"]  # type: ignore[index]
    preview, _ = execute(launcher, env, "install", "--preview")
    assert preview["ok"] is True
    assert list(home.iterdir()) == []
    occupied = home / "someone else"
    occupied.mkdir()
    owner = occupied / "keep"
    owner.write_text("owner data", encoding="utf-8")
    result, _ = execute(launcher, env, "install", "--to", str(occupied), passes=False)
    assert "not empty or owned" in str(result)
    assert owner.read_text(encoding="utf-8") == "owner data"


@pytest.fixture
def offline(download: tuple[Path, Path, dict[str, str]]) -> tuple[Path, Path, dict[str, str], Path]:
    launcher, home, env = download
    ocr = installed_directory(TOOLS.parent.parent) / "ocr"
    assert ocr.is_file(), "Prepare the pinned OCR through setup-dev"
    return launcher, home, {**env, "PIP_FIND_LINKS": str(runtime_wheelhouse())}, ocr


@pytest.mark.level("integration")
def test_real_first_install_and_repair(offline: tuple[Path, Path, dict[str, str], Path]) -> None:
    launcher, home, env, asset = offline
    original_home_mode = home.stat().st_mode
    execute(launcher, env, "install", "--ocr-asset", str(asset), umask=0o002)
    assert home.stat().st_mode == original_home_mode
    target = home / ".factory"
    factory = target / "bin/factory"
    discovery, _ = execute(factory, env, "help")
    assert discovery["schema_version"] == 1
    commands = discovery["commands"]
    assert isinstance(commands, list)
    paths = {tuple(command["path"]) for command in commands}
    assert {("workflow", "config"), ("checks", "run"), ("project", "context")} <= paths
    assert ("tooling", "check") not in paths
    config = target / "factories/current/factory.yaml"
    owned = target / "factories/current/workflow/router.md"
    venv = target / ".venv"
    expected_site = venv / "lib/python3.14/site-packages"
    assert not (expected_site / "pytest").exists()
    assert not (venv / runtime_wheelhouse().name).exists()
    assert list((target / "projects").iterdir()) == []
    assert not list(target.rglob("USER.md"))
    diagnosis, _ = execute(factory, env, "doctor")
    data = diagnosis["result"]
    assert isinstance(data, dict)
    assert data["executable"] == str(venv / "bin/python")
    assert data["package"] == str(target / "engine/factory")
    assert Path(data["yaml"]).is_relative_to(expected_site)
    before, _ = execute(launcher, env, "install", "--help")
    after, _ = execute(factory, env, "help", "install")
    before_command = before["commands"][0]  # type: ignore[index]
    after_command = after["commands"][0]  # type: ignore[index]
    assert {k: v for k, v in before_command.items() if k != "usage"} == {
        k: v for k, v in after_command.items() if k != "usage"
    }

    ocr = target / "integrations/ocr/installed/ocr"
    size = ocr.stat().st_size
    with ocr.open("ab") as binary:
        binary.write(b"unexpected")
    repeated, _ = execute(launcher, env, "install", passes=False)
    diagnosed, _ = execute(factory, env, "doctor", passes=False)
    repeat_error = repeated["error"]
    doctor_error = diagnosed["error"]
    assert isinstance(repeat_error, dict) and isinstance(doctor_error, dict)
    assert "ocr" in repeat_error["message"].lower()
    assert repeat_error["message"] == doctor_error["message"]
    assert ocr.stat().st_size == size + len(b"unexpected")
    with ocr.open("r+b") as binary:
        binary.truncate(size)

    config.write_bytes(config.read_bytes() + b"\n# user retained\n")
    settings = config.read_bytes()
    environment_key = venv.stat().st_ino
    execute(launcher, env, "install")
    assert config.read_bytes() == settings
    assert venv.stat().st_ino == environment_key
    owned_bytes = owned.read_bytes()
    owned.unlink()
    failed, _ = execute(factory, env, "doctor", passes=False)
    assert "router.md" in str(failed)
    execute(launcher, env, "install", "--repair", umask=0o002)
    assert home.stat().st_mode == original_home_mode
    assert owned.read_bytes() == owned_bytes
    assert config.read_bytes() == settings
    assert venv.stat().st_ino == environment_key
    assert list((target / "projects").iterdir()) == []

    executed = home / "foreign-program-ran"
    foreign = home / "python"
    foreign.write_text(f"#!/bin/sh\ntouch {executed.as_posix()!r}\n", encoding="utf-8")
    foreign.chmod(0o755)
    python = venv / "bin/python"
    original = python.readlink()
    python.unlink()
    python.symlink_to(foreign)
    failed, _ = execute(factory, env, "help", passes=False)
    assert "foreign interpreter" in str(failed)
    assert not executed.exists()
    python.unlink()
    python.symlink_to(original)

    injected = expected_site / "factory.py"
    injected.write_text(f"from pathlib import Path\nPath({str(executed)!r}).touch()\n")
    failed, _ = execute(factory, env, "help", passes=False)
    assert "Foreign module" in str(failed)
    assert not executed.exists()
    injected.unlink()
    venv.rename(home / "moved venv")
    failed, _ = execute(factory, env, "help", passes=False)
    assert "environment witness" in str(failed)
    missing_ocr = target / "integrations/ocr/installed/ocr"
    missing_ocr.unlink()
    execute(launcher, env, "install", "--repair", "--ocr-asset", str(asset))
    execute(factory, env, "doctor")
    assert config.read_bytes() == settings


@pytest.mark.level("integration")
@pytest.mark.parametrize("fault", ["missing", "wrong-hash"])
def test_dependency_failure_does_not_admit_a_launcher(
    offline: tuple[Path, Path, dict[str, str], Path], fault: str
) -> None:
    launcher, home, env, asset = offline
    wheelhouse = home / "wheels"
    wheelhouse.mkdir()
    wheels = Path(env["PIP_FIND_LINKS"])
    for wheel in wheels.glob("*.whl"):
        if wheel.name.startswith("annotated_types-"):
            if fault == "wrong-hash":
                shutil.copyfile(wheel, wheelhouse / wheel.name)
                with (wheelhouse / wheel.name).open("ab") as out:
                    out.write(b"not the pinned wheel")
        else:
            (wheelhouse / wheel.name).symlink_to(wheel)
    failure, stderr = execute(
        launcher,
        {**env, "PIP_FIND_LINKS": str(wheelhouse)},
        "install",
        "--ocr-asset",
        str(asset),
        passes=False,
    )
    assert "install_failed" in str(failure)
    assert ("HASHES" if fault == "wrong-hash" else "No matching distribution") in stderr
    factory = home / ".factory/bin/factory"
    failure, _ = execute(factory, env, "help", passes=False)
    assert "installation is incomplete" in str(failure)
    if fault == "missing":
        target = home / ".factory"
        pending = target / ".venv.pending"
        shutil.rmtree(target / ".venv")
        pending.mkdir()
        receipt_path = target / "installation.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt.pop("environment")
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        witness = pending.stat().st_ino
        foreign = pending / "leave alone"
        foreign.write_text("not owned", encoding="utf-8")
        failed, _ = execute(
            launcher, env, "install", "--repair", "--ocr-asset", str(asset), passes=False
        )
        assert "Unowned files" in str(failed)
        assert foreign.read_text(encoding="utf-8") == "not owned"
        foreign.unlink()
        execute(launcher, env, "install", "--repair", "--ocr-asset", str(asset))
        assert (target / ".venv").stat().st_ino == witness
        assert not pending.exists()
        execute(factory, env, "doctor")
