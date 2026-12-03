from __future__ import annotations

import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from factory.isolated_runs.delivery import DeliveryError, deliver_branch
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchiveError,
    capture_git,
    restore_git_archive,
    verify_git_archive,
)


def git(root: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *argv],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


class ArchiveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.source = self.home / "source"
        self.source.mkdir()
        self.archive = self.home / "archive"
        git(self.source, "init", "--initial-branch=main")
        git(self.source, "config", "user.name", "Test")
        git(self.source, "config", "user.email", "test@example.invalid")
        (self.source / "removed").write_text("base", encoding="utf-8")
        (self.source / "retained").write_text("base", encoding="utf-8")
        (self.source / ".gitignore").write_text("ignored\n", encoding="utf-8")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "base")
        self.base = git(self.source, "rev-parse", "HEAD")

    def test_restore_accepted_head_and_exact_tree_after_worktree_moves(self) -> None:
        (self.source / "removed").unlink()
        (self.source / "retained").write_text("accepted", encoding="utf-8")
        git(self.source, "add", "-A")
        git(self.source, "commit", "-m", "accepted")
        accepted = git(self.source, "rev-parse", "HEAD")
        tree = git(self.source, "rev-parse", "HEAD^{tree}")
        git(self.source, "checkout", "--detach", self.base)
        self.assertTrue((self.source / "removed").exists())

        receipt = capture_git(self.source, "one", self.base, accepted, self.archive)
        self.assertEqual(receipt.tree_sha, tree)
        self.assertEqual(
            capture_git(self.source, "one", self.base, accepted, self.archive), receipt
        )
        git(self.source, "init", "--bare", str(self.home / "blank.git"))
        restored = self.home / "blank.git"
        self.assertEqual(restore_git_archive(restored, "one", self.archive, receipt), accepted)
        self.assertEqual(restore_git_archive(restored, "one", self.archive, receipt), accepted)
        self.assertEqual(git(restored, "ls-tree", "--name-only", accepted), ".gitignore\nretained")
        self.assertEqual(git(restored, "rev-parse", f"{accepted}^{{tree}}"), tree)
        self.assertEqual(git(restored, "for-each-ref", "refs/heads"), "")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(GitArchiveError, "tree disagrees"):
            verify_git_archive(self.archive, replace(receipt, tree_sha=self.base))
        with (self.archive / BUNDLE_NAME).open("ab") as bundle:
            bundle.write(b"tampering")
        with self.assertRaisesRegex(GitArchiveError, "hash disagrees"):
            verify_git_archive(self.archive, receipt)

    def test_cancelled_capture_preserves_dirty_state_and_excludes_credentials(self) -> None:
        (self.source / "removed").unlink()
        (self.source / "retained").write_text("edited", encoding="utf-8")
        git(self.source, "add", "retained")
        (self.source / "untracked").write_text("work to recover", encoding="utf-8")
        (self.source / "ignored").write_text("excluded", encoding="utf-8")
        (self.source / ".gitignore").write_text("ignored\ntracked-ignored\n", encoding="utf-8")
        (self.source / "tracked-ignored").write_text("staged work", encoding="utf-8")
        git(self.source, "add", "--force", "tracked-ignored")
        (self.source / ".env").write_text("fixture only", encoding="utf-8")
        (self.source / ".codex").mkdir()
        (self.source / ".codex" / "auth.json").write_text("fixture only", encoding="utf-8")
        initial = git(self.source, "status", "--short")
        receipt = capture_git(self.source, "cancel", self.base, None, self.archive)
        self.assertIsNone(receipt.accepted_sha)
        self.assertEqual(git(self.source, "status", "--short"), initial)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertEqual(
            git(self.source, "ls-tree", "--name-only", receipt.result_sha),
            ".gitignore\nretained\ntracked-ignored\nuntracked",
        )
        self.assertEqual(
            git(self.source, "show", f"{receipt.result_sha}:untracked"), "work to recover"
        )
        with self.assertRaisesRegex(GitArchiveError, "no accepted commit"):
            restore_git_archive(self.source, "cancel", self.archive, receipt)

    def test_reject_credential_from_intermediate_accepted_commit(self) -> None:
        (self.source / ".env").write_text("fixture only", encoding="utf-8")
        git(self.source, "add", ".env")
        git(self.source, "commit", "-m", "added")
        git(self.source, "rm", ".env")
        git(self.source, "commit", "-m", "removed")
        accepted = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(GitArchiveError, "credential path"):
            capture_git(self.source, "secret", self.base, accepted, self.archive)
        self.assertFalse((self.archive / BUNDLE_NAME).exists())

    def test_deliver_branch_preserves_checkout_and_conflict(self) -> None:
        self.assertEqual(deliver_branch(self.source, self.base, "result"), "result")
        self.assertEqual(deliver_branch(self.source, self.base, "result"), "result")
        (self.source / "retained").write_text("newer", encoding="utf-8")
        git(self.source, "add", "retained")
        git(self.source, "commit", "-m", "newer")
        tip = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DeliveryError, "different commit"):
            deliver_branch(self.source, tip, "result")
        self.assertEqual(git(self.source, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.source, "rev-parse", "result"), self.base)
