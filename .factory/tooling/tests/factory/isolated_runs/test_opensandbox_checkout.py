"""Use the deployed Git checkout script with a controller-only Git bundle."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory.isolated_runs.opensandbox_transfer import _CHECKOUT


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
