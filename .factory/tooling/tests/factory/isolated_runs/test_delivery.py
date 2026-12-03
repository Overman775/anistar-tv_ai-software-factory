from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.isolated_runs.delivery import DeliveryError, deliver_pr


def git(root: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *argv],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


class DeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / "remote.git"
        self.checkout = self.root / "checkout"
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "init", "--initial-branch=main", str(self.checkout))
        git(self.checkout, "config", "user.name", "Test")
        git(self.checkout, "config", "user.email", "test@example.invalid")
        git(self.checkout, "remote", "add", "origin", str(self.remote))
        git(self.checkout, "commit", "--allow-empty", "-m", "base")
        self.base = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "push", "origin", "main")
        git(self.checkout, "commit", "--allow-empty", "-m", "accepted")
        self.accepted = git(self.checkout, "rev-parse", "HEAD")
        self.ref = "refs/heads/factory/isolated/one"

    def test_lost_pull_request_receipt_recovers_existing_immutable_result(self) -> None:
        url = "https://github.example/owner/project/pull/42"
        receipt = subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                [
                    {
                        "url": url,
                        "baseRefName": "main",
                        "headRefName": "factory/isolated/one",
                        "headRefOid": self.accepted,
                        "isCrossRepository": False,
                    }
                ]
            ),
            "",
        )
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        lost = subprocess.CompletedProcess([], 1, "", "lost response")
        with (
            patch(
                "factory.isolated_runs.delivery._remote_repository", return_value="owner/project"
            ),
            patch(
                "factory.isolated_runs.delivery._gh", side_effect=[missing, lost, receipt, receipt]
            ) as gh,
        ):
            self.assertEqual(deliver_pr(self.checkout, "one", self.accepted, "main"), url)
            self.assertEqual(deliver_pr(self.checkout, "one", self.accepted, "main"), url)
        self.assertEqual(
            [call.args[1] for call in gh.call_args_list], ["list", "create", "list", "list"]
        )
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.accepted)
        self.assertEqual(git(self.checkout, "for-each-ref", self.ref), "")
        self.assertEqual(git(self.checkout, "symbolic-ref", "--short", "HEAD"), "main")

    def test_remote_branch_conflict_is_preserved_without_creating_pr(self) -> None:
        git(self.checkout, "push", "origin", f"{self.base}:{self.ref}")
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        with (
            patch(
                "factory.isolated_runs.delivery._remote_repository", return_value="owner/project"
            ),
            patch("factory.isolated_runs.delivery._gh", return_value=missing) as gh,
        ):
            with self.assertRaisesRegex(DeliveryError, "different commit"):
                deliver_pr(self.checkout, "one", self.accepted, "main")
        self.assertEqual([call.args[1] for call in gh.call_args_list], ["list"])
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.base)

    def test_explicit_pr_delivery_respects_the_repositories_pre_push_hook(self) -> None:
        hooks = self.checkout / ".git/hooks"
        hook = hooks / "pre-push"
        hook.write_text(
            "#!/bin/sh\nprintf 'push blocked by fixture\\n' >&2\nexit 1\n", encoding="utf-8"
        )
        hook.chmod(0o755)
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        with (
            patch(
                "factory.isolated_runs.delivery._remote_repository", return_value="owner/project"
            ),
            patch("factory.isolated_runs.delivery._gh", return_value=missing) as gh,
        ):
            with self.assertRaisesRegex(DeliveryError, "push blocked by fixture"):
                deliver_pr(self.checkout, "one", self.accepted, "main")
        self.assertEqual([call.args[1] for call in gh.call_args_list], ["list"])
        self.assertEqual(git(self.remote, "for-each-ref", self.ref), "")
