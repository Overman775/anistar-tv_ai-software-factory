from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import Request
from factory.isolated_runs.project import submit
from factory.isolated_runs.worktree import create
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, atomic_json
from factory.runtime.workspace import prepare_workspace
from tests import CLI
from tests.fixture_bundle import ROOT


class WorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="factory-workspace-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "source checkout"
        self.config = self.root / ".factory/factory.yaml"
        shutil.copytree(ROOT, self.config.parent)
        self.graph = self.root.parent / "graph.json"
        self.graph.write_text("{}", encoding="utf-8")

    def mode(self, mode: str) -> None:
        raw = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        raw["execution"]["workspace"] = mode
        self.config.write_text(yaml.safe_dump(raw), encoding="utf-8")

    def invoke(self, *args: str, workspace: Path | None = None) -> subprocess.CompletedProcess[str]:
        root = workspace or self.root
        return subprocess.run(
            [
                *CLI,
                "workflow",
                "--workspace",
                str(root),
                "--config",
                str(root / ".factory/factory.yaml"),
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def git(self, *args: str, workspace: Path | None = None) -> str:
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(workspace or self.root),
                "-c",
                "user.name=Factory Test",
                "-c",
                "user.email=factory@example.invalid",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            text=True,
        ).strip()

    def test_omitted_workspace_preserves_current_checkout(self) -> None:
        result = self.invoke("prepare-workspace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["result"],
            {"mode": "shared", "workspace": str(self.root), "config": str(self.config)},
        )

    def test_isolated_modes_require_the_host_registry(self) -> None:
        for mode in ("container", "worktree"):
            self.mode(mode)
            for args in (("prepare-workspace",), ("init", str(self.graph))):
                with self.subTest(mode=mode, action=args[0]):
                    result = self.invoke(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("runs submit from the controlling checkout", result.stderr)
        self.assertFalse((self.root / ".factory/memory/workflow.sqlite3").exists())

    def test_worktree_uses_committed_checkout_and_reuses_prepared_directory(self) -> None:
        self.mode("worktree")
        self.git("init", "-q")
        (self.root / ".gitignore").write_text(
            "local-data\n/.factory/diagnostics/\n/.factory/memory/workflow.sqlite3*\n",
            encoding="utf-8",
        )
        (self.root / "local-data").write_text("local", encoding="utf-8")
        source = self.root / "tracked.txt"
        source.write_text("before", encoding="utf-8")
        self.git("add", ".")
        self.git("add", "-f", ".factory/factory.yaml")
        self.git("commit", "-qm", "Fixture")
        original = self.git("rev-parse", "HEAD")
        original_branch = self.git("rev-parse", "--abbrev-ref", "HEAD")

        request = Request(key="owner-key", task="Worktree fixture")
        source.write_text("uncommitted", encoding="utf-8")
        with self.assertRaisesRegex(Invalid, "require a clean checkout"):
            submit(self.root, str(self.config), request)
        source.write_text("before", encoding="utf-8")
        run = submit(self.root, str(self.config), request)
        target = create(self.root, run)
        self.assertEqual(create(self.root, run), target)
        self.assertEqual(target.parent, self.root.parent)
        self.assertRegex(
            self.git("rev-parse", "--abbrev-ref", "HEAD", workspace=target),
            r"^worktree/factory-run-[0-9a-f]{12}$",
        )
        self.assertEqual(self.git("rev-parse", "HEAD", workspace=target), original)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), original_branch)
        self.assertFalse((target / "local-data").exists())
        (target / "tracked.txt").write_text("agent edit", encoding="utf-8")
        self.assertEqual(source.read_text(encoding="utf-8"), "before")
        control = self.root.parent / "receiver"
        config_path = target / run.config_path
        binding = Binding(
            run_id=run.id,
            workspace=str(target),
            config_path=run.config_path,
            task=request.task,
            mode="worktree",
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        with patch.dict(os.environ, {CONTROL: str(control)}):
            selected = prepare_workspace(target, load_config(config_path))
        self.assertEqual(
            selected, {"mode": "worktree", "workspace": str(target), "config": str(config_path)}
        )

    def test_unknown_workspace_is_rejected_at_config_boundary(self) -> None:
        self.mode("sandbox")
        with self.assertRaisesRegex(Invalid, r"execution.workspace"):
            load_config(self.config)
