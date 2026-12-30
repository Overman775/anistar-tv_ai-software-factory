from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import Request, TerminalAuthority
from factory.isolated_runs.project import submit
from factory.isolated_runs.worktree import create
from factory.review import local_snapshot
from factory.runtime import graph_inputs, workspace
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, atomic_json
from factory.runtime.workspace import (
    commit_managed_candidate,
    plan_managed_terminal,
    prepare_workspace,
)
from tests import CLI
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.fixture_bundle import ROOT


@pytest.mark.level("integration")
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
        fixture = WorkflowFixture(self.addCleanup)
        project = self.config.parent / "project/project.yaml"
        project.write_text(fixture.profile_text(), encoding="utf-8")
        shutil.copyfile(fixture.root / "AGENTS.md", self.root / "AGENTS.md")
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

        fixture.g["agents"]["author"]["profile"] = "middle-implementer"
        proposal = graph_inputs.propose(self.root, graph_inputs.PROPOSAL.validate_python(fixture.g))
        request = Request(accept_local_commit=True, key="owner-key", task=proposal)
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

    def test_shared_terminal_grant_and_exact_output_scope(self) -> None:
        self.git("init", "-q", "-b", "main")
        target = self.root / "target.txt"
        outside = self.root / "read-only.txt"
        target.write_text("previous")
        outside.write_text("read-only baseline")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        original = self.git("rev-parse", "HEAD")
        control = self.root.parent / "receiver"
        binding = Binding(
            run_id="run-123456789abc",
            workspace=str(self.root),
            config_path=".factory/factory.yaml",
            task="fixture",
            mode="shared",
            source_branch="main",
            base_sha=original,
            terminal_authority=TerminalAuthority(
                request_sha256="a" * 64, accept_local_commit=False
            ),
        )
        plan = plan_managed_terminal(self.root, control, binding, frozenset(), "Read-only verified")
        accepted = commit_managed_candidate(self.root, control, binding, plan)
        self.assertEqual(original, accepted.sha)
        self.assertEqual(original, self.git("rev-parse", "refs/heads/main"))
        self.assertEqual(1, int(self.git("rev-list", "--count", "HEAD")))
        control = self.root.parent / "second-receiver"
        scope = frozenset({"target.txt"})
        with self.assertRaisesRegex(Invalid, "requires --accept-local-commit"):
            plan_managed_terminal(self.root, control, binding, scope, "Writing verified")
        binding = binding.model_copy(
            update={
                "terminal_authority": TerminalAuthority(
                    request_sha256="b" * 64,
                    accept_local_commit=True,
                )
            }
        )
        with self.assertRaisesRegex(Invalid, "no changes"):
            plan_managed_terminal(self.root, control, binding, scope, "Writing verified")
        target.write_text("owned update")
        outside.write_text("reader edit")
        self.git("add", "--", outside.name)
        with self.assertRaisesRegex(Invalid, "outside owned output"):
            plan_managed_terminal(self.root, control, binding, scope, "Writing verified")
        self.assertFalse(control.exists())
        self.assertEqual(original, self.git("rev-parse", "HEAD"))
        self.assertEqual(outside.name, self.git("diff", "--cached", "--name-only"))

    def test_terminal_output_checks_one_ordered_batch_and_keeps_first_error(self) -> None:
        self.git("init", "-q", "-b", "main")
        names = ["-file", "name with spaces", "same[1]", "данные"]
        if os.name != "nt":
            names.extend(["same[*]", "tabs\tand\nlines"])
        for name in names:
            (self.root / name).write_bytes(b"same" if name in names[:2] else name.encode())
        executable = self.root / names[0]
        if os.name != "nt":
            executable.chmod(0o755)
        self.git("--literal-pathspecs", "add", "--", *names)
        tree = self.git("write-tree")
        paths = frozenset([*names, "deleted"])
        ordered = [name for name in paths if name != "deleted"]
        with patch.object(workspace, "_run_git", wraps=workspace._run_git) as git:
            workspace._check_output_bytes(self.root, tree, paths)
        self.assertEqual(
            [call.args[1:] for call in git.call_args_list if call.args[1] == "hash-object"],
            [("hash-object", "--no-filters", "--", *ordered)],
        )
        if os.name != "nt":
            executable.chmod(0o644)
            with self.assertRaisesRegex(Invalid, "Terminal output differs: -file"):
                workspace._check_output_bytes(self.root, tree, paths)
            executable.chmod(0o755)
        with (
            patch.object(
                workspace, "_run_git", return_value=subprocess.CompletedProcess(["git"], 0, "", "")
            ),
            self.assertRaisesRegex(Invalid, "Incomplete terminal output hash list"),
        ):
            workspace._check_output_blobs(self.root, {}, {"file": "100644"})
        first, last = (self.root / ordered[0], self.root / ordered[-1])
        original = first.read_bytes()
        last.unlink()
        first.write_bytes(b"changed")
        with self.assertRaises(Invalid) as error:
            workspace._check_output_bytes(self.root, tree, paths)
        self.assertEqual(str(error.exception), f"Terminal output differs: {first.name}")
        first.write_bytes(original)
        with self.assertRaises(Invalid) as error:
            workspace._check_output_bytes(self.root, tree, paths)
        self.assertEqual(str(error.exception), f"Terminal deletion differs: {last.name}")
        last.symlink_to(first)
        with self.assertRaisesRegex(Invalid, "Symlink path"):
            workspace._check_output_bytes(self.root, tree, paths)
        last.unlink()
        last.hardlink_to(first)
        with self.assertRaisesRegex(Invalid, "Hardlinked scope"):
            workspace._check_output_bytes(self.root, tree, paths)

    def test_terminal_output_reports_a_mismatch_before_a_later_git_read_error(self) -> None:
        self.git("init", "-q", "-b", "main")
        first = self.root / "first"
        first.write_bytes(b"original")
        entries = {"first": ["100644", "blob", self.git("hash-object", "--", "first")]}
        # The second file disappeared after its mode was checked.
        modes = {"first": "100644", "missing": "100644"}
        with self.assertRaisesRegex(Invalid, "Git workspace preparation failed"):
            workspace._check_output_blobs(self.root, entries, modes)
        first.write_bytes(b"changed")
        with self.assertRaisesRegex(Invalid, "Terminal output differs: first"):
            workspace._check_output_blobs(self.root, entries, modes)

    def test_shared_terminal_includes_new_ignored_output_and_checks_its_bytes_before_ref(
        self,
    ) -> None:
        self.git("init", "-q", "-b", "main")
        ignores = self.root / ".gitignore"
        ignores.write_text(".factory/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "Fixture")
        base = self.git("rev-parse", "HEAD")
        control = self.root.parent / "receiver"
        binding = Binding(
            run_id="run-123456789abc",
            workspace=str(self.root),
            config_path=".factory/factory.yaml",
            task="fixture",
            mode="shared",
            source_branch="main",
            base_sha=base,
            terminal_authority=TerminalAuthority(request_sha256="a" * 64, accept_local_commit=True),
        )
        ignores.write_text(".factory/\ngenerated.txt\n")
        generated = self.root / "generated.txt"
        generated.write_text("reviewed")
        scope = frozenset({ignores.name, generated.name})
        review = local_snapshot.capture(self.root, base=base, scope=sorted(scope))
        plan = plan_managed_terminal(self.root, control, binding, scope, "Writing verified")
        self.assertEqual(set(plan.paths), scope)
        generated.write_text("changed after Review")
        with self.assertRaisesRegex(Invalid, "Terminal output differs: generated.txt"):
            commit_managed_candidate(self.root, control, binding, plan)
        self.assertEqual(base, self.git("rev-parse", "refs/heads/main"))
        self.assertEqual("", self.git("diff", "--cached", "--name-only"))
        generated.write_text("reviewed")
        result = commit_managed_candidate(self.root, control, binding, plan)
        self.assertEqual("reviewed", self.git("show", f"{result.sha}:{generated.name}"))
        self.assertTrue(local_snapshot.matches_checkout(review, self.root, managed_commit=result))
