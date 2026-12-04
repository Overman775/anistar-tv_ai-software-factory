"""Exercise isolated request identity and PR delivery through the public CLI."""

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch

from factory.cli import main
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import Request, Result, Run
from factory.isolated_runs.git_archive import capture_git
from factory.isolated_runs.history import Manifest
from factory.isolated_runs.project import git, run_directory
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import atomic_json

CONFIG = ".factory/factory.yaml"
ALTERNATE = ".factory/alternate.yaml"
PR_URL = "https://github.example/owner/project/pull/42"


class IsolatedRunsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "project"
        self.root.mkdir()
        self.registry = Registry(self.root)
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Run fixture")
        git(self.root, "config", "user.email", "run@example.invalid")
        (self.root / ".factory/graphs").mkdir(parents=True)
        source = FACTORY_ROOT / "tooling/tests/data/factory.yaml"
        for name in (CONFIG, ALTERNATE):
            shutil.copyfile(source, self.root / name)
        shutil.copyfile(
            FACTORY_ROOT / "graphs/isolated-run.yaml",
            self.root / ".factory/graphs/isolated-run.yaml",
        )
        (self.root / ".gitignore").write_text(".factory/memory/\n.factory/diagnostics/\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "fixture")
        self.wake = self.enterContext(patch("factory.isolated_runs.cli.wake"))

    def args(self, *args: str, config: str = CONFIG) -> list[str]:
        return ["runs", "--workspace", str(self.root), "--config", config, *args, "--json"]

    def command(self, *args: str, config: str = CONFIG, code: int = 0) -> dict[str, Any]:
        output = io.StringIO()
        with redirect_stdout(output):
            actual = main(self.args(*args, config=config))
        payload = json.loads(output.getvalue())
        self.assertEqual(actual, code, payload)
        result = payload["result"] if actual == 0 else payload["error"]
        assert isinstance(result, dict)
        return result

    def submit(self, key: str, *options: str) -> str:
        result = self.command(
            "submit", "--key", key, "--task", "fixture", "--mode", "worktree", *options
        )
        return str(result["id"])

    def test_same_key_requires_same_config_even_when_head_changes(self) -> None:
        request = ("submit", "--key", "same", "--task", "fixture", "--mode", "worktree")
        original = self.command(*request)
        git(self.root, "commit", "--allow-empty", "-m", "move HEAD")
        self.assertEqual(self.command(*request, config=str(self.root / CONFIG)), original)
        error = self.command(*request, config=ALTERNATE, code=1)
        self.assertIn("different inputs", error["message"])
        self.assertEqual([run.id for run in self.registry.list()], [original["id"]])
        self.assertEqual(self.wake.call_count, 2)
        self.assertFalse((self.root.parent / f"project-factory-{original['id']}").exists())

    def test_concurrent_same_key_for_different_configs_registers_once(self) -> None:
        checked = Barrier(2, timeout=10)
        existing: Callable[..., Run | None] = Registry.existing

        def overlap(registry: Registry, request: Request, *config: str) -> Run | None:
            prior = existing(registry, request, *config)
            checked.wait()
            return prior

        def submit(config: str) -> int:
            return main(
                self.args(
                    "submit",
                    "--key",
                    "same",
                    "--task",
                    "fixture",
                    "--mode",
                    "worktree",
                    config=config,
                )
            )

        with (
            patch.object(Registry, "existing", autospec=True, side_effect=overlap),
            patch("factory.isolated_runs.cli.emit_json"),
            patch("factory.cli.emit_error") as error,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            codes = sorted(pool.map(submit, (CONFIG, ALTERNATE)))
        self.assertEqual(codes, [0, 1])
        self.assertIn("different inputs", str(error.call_args))
        self.assertEqual(len(self.registry.list()), 1)
        self.wake.assert_called_once()
        self.assertFalse(list(self.root.parent.glob("project-factory-*")))

    def finish(self, run_id: str) -> str:
        """Supply an accepted commit and a real Git bundle in place of a live Implement."""
        self.registry.admit(lambda _: 1)
        run = self.registry.get(run_id)
        self.assertTrue(run.reserved)
        assert run.base is not None
        branch = git(self.root, "branch", "--show-current")
        git(self.root, "switch", "--detach", run.base.commit)
        (self.root / "result.txt").write_text(run_id)
        git(self.root, "add", "result.txt")
        git(self.root, "commit", "-m", "accepted")
        accepted = git(self.root, "rev-parse", "HEAD")
        archive = run_directory(self.root, run_id) / "archive"
        evidence = capture_git(self.root, run_id, run.base.commit, accepted, archive)
        git(self.root, "switch", branch)
        result = Result(outcome="completed", reason="fixture", accepted_sha=accepted)
        manifest = Manifest(
            run_id=run_id, result=result, git=evidence, journal_sha256=None, metrics={}
        )
        atomic_json(archive / "manifest.json", manifest.model_dump(mode="json"))
        self.registry.change(
            run_id,
            lambda record: record.model_copy(
                update={"result": result, "archive": archive.relative_to(self.root).as_posix()}
            ),
        )
        self.registry.finalize(run_id)
        return accepted

    def develop_parent(self) -> str:
        git(self.root, "switch", "-c", "develop")
        git(self.root, "commit", "--allow-empty", "-m", "develop only")
        parent = self.submit("develop-parent")
        self.finish(parent)
        git(self.root, "switch", "main")
        return parent

    def observe_prs(self) -> list[tuple[str, str, str]]:
        """Use local Git for pushes and an in-memory GitHub CLI for PR receipts."""
        remote = self.root.parent / "remote.git"
        git(self.root, "init", "--bare", str(remote))
        git(self.root, "remote", "add", "origin", str(remote))
        branches = git(
            self.root, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
        git(self.root, "push", "origin", *branches)
        records: list[tuple[str, str, str]] = []

        def gh(_root: Path, action: str, *args: str) -> subprocess.CompletedProcess[str]:
            head = args[args.index("--head") + 1]
            if action == "create":
                base = args[args.index("--base") + 1]
                sha = git(remote, "rev-parse", f"refs/heads/{head}")
                records.append((head, base, sha))
                return subprocess.CompletedProcess([], 0, PR_URL, "")
            receipts = [
                {
                    "url": PR_URL,
                    "baseRefName": base,
                    "headRefName": ref,
                    "headRefOid": sha,
                    "isCrossRepository": False,
                }
                for ref, base, sha in records
                if ref == head
            ]
            return subprocess.CompletedProcess([], 0, json.dumps(receipts), "")

        self.enterContext(
            patch("factory.isolated_runs.delivery._remote_repository", return_value="owner/project")
        )
        self.enterContext(patch("factory.isolated_runs.delivery._gh", side_effect=gh))
        return records

    def assert_explicit_delivery(
        self, child: str, accepted: str, records: list[tuple[str, str, str]]
    ) -> None:
        first = self.command("pr", child, "--base", "develop")
        self.assertEqual(first["accepted_sha"], accepted)
        self.assertEqual(first["delivery"], PR_URL)
        self.assertEqual(self.command("pr", child, "--base", "develop"), first)
        self.assertEqual(records, [(f"factory/isolated/{child}", "develop", accepted)])

    def test_cross_branch_dependency_blocks_requested_pr_until_owner_selects_base(self) -> None:
        parent = self.develop_parent()
        child = self.submit("cross-branch", "--after", parent, "--pr")
        accepted = self.finish(child)
        records = self.observe_prs()
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [])
        error = self.command("status", child)["delivery_error"]
        self.assertIn("--base", error or "")
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)
        status = self.command("status", child)
        self.assertTrue(status["requested_delivery_done"])
        self.assertIsNone(status["delivery_error"])
        self.assertFalse(self.registry.pending_publication())

    def test_retargeted_dependency_blocks_manual_pr_before_any_push(self) -> None:
        develop = self.develop_parent()
        same_branch = self.submit("main-parent")
        self.finish(same_branch)
        child = self.submit("retargeted", "--after", same_branch)
        self.command("after", child, develop)
        accepted = self.finish(child)
        records = self.observe_prs()
        error = self.command("pr", child, code=1)
        self.assertIn("--base", error["message"])
        self.assertEqual(records, [])
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)

    def test_independent_run_uses_the_recorded_branch(self) -> None:
        git(self.root, "switch", "-c", "develop")
        isolated = self.submit("independent")
        accepted = self.finish(isolated)
        git(self.root, "switch", "main")
        records = self.observe_prs()
        published = self.command("pr", isolated)
        self.assertEqual(published["accepted_sha"], accepted)
        self.assertEqual(records, [(f"factory/isolated/{isolated}", "develop", accepted)])

    def test_deeper_cross_branch_dependency_requires_explicit_base_at_submission(self) -> None:
        develop = self.develop_parent()
        main = self.submit("middle", "--after", develop)
        self.finish(main)
        child = self.submit("last", "--after", main, "--pr", "--base", "develop")
        accepted = self.finish(child)
        records = self.observe_prs()
        self.assertIn("--base", self.command("pr", child, code=1)["message"])
        self.assertEqual(records, [])
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assert_explicit_delivery(child, accepted, records)
        self.assertTrue(self.command("status", child)["requested_delivery_done"])

    def test_retarget_to_same_branch_allows_automatic_pr(self) -> None:
        develop = self.develop_parent()
        main = self.submit("main-parent")
        self.finish(main)
        child = self.submit("retargeted", "--after", develop, "--pr")
        self.command("after", child, main)
        accepted = self.finish(child)
        records = self.observe_prs()
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [(f"factory/isolated/{child}", "main", accepted)])
        self.assertTrue(self.command("status", child)["requested_delivery_done"])
