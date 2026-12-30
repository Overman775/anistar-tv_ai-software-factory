"""Use the deployed Git checkout script with a controller-only Git bundle."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

from factory.isolated_runs.opensandbox_transfer import _CHECKOUT, runtime_receiver_command


@pytest.mark.level("integration")
@unittest.skipUnless(os.name == "posix", "The remote checkout runs in a Linux shell")
class RemoteCheckoutTests(unittest.TestCase):
    def test_bundle_installs_exact_git_base_with_no_origin(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        controller = root / "controller"
        sandbox = root / "sandbox"
        bundle = root / "base.bundle"
        controller.mkdir()
        sandbox.mkdir()

        def git(workspace: Path, *args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(workspace), *args], text=True, capture_output=True, check=True
            ).stdout.strip()

        git(controller, "init", "--quiet", "--initial-branch=factory-base", "--object-format=sha1")
        (controller / "private-base.txt").write_text("unpublished fixture\n", encoding="utf-8")
        git(controller, "add", ".")
        git(
            controller,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "base",
        )
        commit = git(controller, "rev-parse", "HEAD")
        tree = git(controller, "rev-parse", "HEAD^{tree}")
        reference = "refs/heads/factory-base"
        git(controller, "bundle", "create", str(bundle), reference)
        commands = [
            "sh",
            "-ec",
            _CHECKOUT,
            "sh",
            "sha1",
            str(bundle),
            reference,
            commit,
            tree,
            "factory-run",
        ]
        subprocess.run(commands, cwd=sandbox, check=True, capture_output=True)
        self.assertFalse(bundle.exists())
        self.assertEqual(git(sandbox, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(sandbox, "rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual(git(sandbox, "remote"), "")
        self.assertEqual(
            (sandbox / "private-base.txt").read_text(encoding="utf-8"), "unpublished fixture\n"
        )
        subprocess.run(commands, cwd=sandbox, check=True, capture_output=True)
        altered = [*commands[:-2], "0" * 40, commands[-1]]
        self.assertNotEqual(
            subprocess.run(altered, cwd=sandbox, capture_output=True, check=False).returncode, 0
        )


@pytest.mark.level("integration")
def test_detached_runtime_launcher_uses_package_instead_of_project(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    runtime = root / "runtime"
    engine = runtime / "engine"
    workspace = root / "project"
    for location, label in ((engine, "packaged receiver"), (workspace, "project receiver")):
        receiver = location / "factory/isolated_runs/receiver.py"
        receiver.parent.mkdir(parents=True)
        (location / "factory/__init__.py").touch()
        receiver.write_text(f"def main():\n    print({label!r})\n", encoding="utf-8")
    payload_sha256 = "e" * 64
    (runtime / "payload.sha256").write_text(payload_sha256, encoding="ascii")
    command = runtime_receiver_command(payload_sha256, "observe")
    result = subprocess.run(
        [sys.executable, *command[1:5], str(engine), *command[6:]],
        cwd=workspace,
        env={"PYTHONPATH": str(workspace)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "packaged receiver"

    (runtime / "payload.sha256").write_text("f" * 64, encoding="ascii")
    result = subprocess.run(
        [sys.executable, *command[1:5], str(engine), *command[6:]],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "payload identity differs" in result.stderr
    assert result.stdout == ""
