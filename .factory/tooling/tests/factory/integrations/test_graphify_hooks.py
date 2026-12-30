"""Exercise Graphify card validation, catalog binding and relocated project commands."""

import json
import os
import runpy
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from factory.integrations import graphify
from factory.integrations.cli import Mode, component_result
from factory.integrations.contracts import IntegrationError
from factory.integrations.files import RECEIPT
from factory.integrations.graphify import launcher_path, python_path, skill_directory
from factory.integrations.hooks import HookScript, Preparation
from factory.paths import FACTORY_ROOT

SHIPPED = FACTORY_ROOT / "integrations/graphify"
HOOK = SHIPPED / "hooks/bind_skill.py"
BASH = shutil.which("bash")


@pytest.mark.level("integration")
class GraphifyCardTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="graphify card ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / SHIPPED.relative_to(FACTORY_ROOT.parent)
        self.folder.mkdir(parents=True)
        self.card = self.folder / "integration.yaml"
        self.official = (SHIPPED / self.card.name).read_text(encoding="utf-8")
        self.card.write_text(self.official, encoding="utf-8")
        shutil.copytree(SHIPPED / "hooks", self.folder / "hooks")
        self.installed = self.folder / "installed"
        self.receipt = self.installed / RECEIPT

    def result(self, mode: Mode, *, dry_run: bool = False) -> dict[str, object]:
        return component_result(self.root, "graphify", graphify.GRAPHIFY, mode, None, None, dry_run)

    def runtime_probes(self) -> list[str]:
        python = python_path(self.installed)
        return [
            "graphify 0.9.125",
            json.dumps([str(python), str(python.parent.parent), "0.9.125"]),
        ]

    def install_official(self) -> None:
        def prepare(preparation: Preparation, phase: str, script: HookScript) -> None:
            if phase == "install":
                folder = skill_directory(preparation.stage)
                folder.mkdir()
                (folder / "SKILL.md").write_text("# Graphify\n", encoding="utf-8")

        with (
            patch.object(Preparation, "run", autospec=True, side_effect=prepare) as hook,
            patch.object(graphify, "run", side_effect=self.runtime_probes()),
        ):
            row = self.result("install")
        self.assertEqual(row["status"], "installed", row)
        hooks = row["hooks_applied"]
        assert isinstance(hooks, dict)
        self.assertEqual(set(hooks), {"install", "postinstall"})
        self.assertEqual([call.args[1] for call in hook.call_args_list], ["install", "postinstall"])
        self.assertEqual(json.loads(self.receipt.read_bytes())["skill_path"], "skills/graphify")

    def test_official_hook_card_installs_and_diagnoses(self) -> None:
        self.install_official()
        with patch.object(graphify, "run", side_effect=self.runtime_probes()):
            row = self.result("diagnose")
        self.assertEqual(row["status"], "ready", row)

    def test_unknown_hook_skill_path_preserves_install_and_rejects_a_matching_legacy_receipt(
        self,
    ) -> None:
        self.install_official()
        invalid = self.official.replace("path: skills/graphify", "path: definitely-missing-skill")
        self.card.write_text(invalid, encoding="utf-8")
        originals = (
            self.receipt,
            skill_directory(self.installed) / "SKILL.md",
            self.root / ".graphifyignore",
        )
        expected = [file.read_bytes() for file in originals]
        with (
            patch.object(Preparation, "run") as hook,
            patch.object(graphify, "run") as runtime,
            patch.object(graphify, "fetch") as inventory,
        ):
            operations: tuple[Mode, ...] = ("install", "diagnose", "repair", "update")
            for operation in operations:
                row = self.result(operation)
                self.assertEqual(row["status"], "failed", row)
                self.assertEqual(row["code"], "graphify_skill_path", row)
                self.assertIn("definitely-missing-skill", str(row["reason"]))
            self.assertEqual(self.result("install", dry_run=True)["code"], "graphify_skill_path")
            self.assertEqual([file.read_bytes() for file in originals], expected)
            legacy = json.loads(expected[0])
            legacy["skill_path"] = "definitely-missing-skill"
            self.receipt.write_text(json.dumps(legacy), encoding="utf-8")
            for operation in operations:
                row = self.result(operation)
                self.assertEqual(row["code"], "graphify_skill_path", row)
                self.assertEqual(row["status"], "failed", row)
            hook.assert_not_called()
            runtime.assert_not_called()
            inventory.assert_not_called()
        self.assertEqual(self.card.read_text(encoding="utf-8"), invalid)
        self.assertEqual(json.loads(self.receipt.read_bytes()), legacy)

    def test_hook_rejects_unreviewed_provenance_before_preparation(self) -> None:
        for original, wrong in (
            ("https://github.com/Graphify-Labs/graphify", "https://example.com/unrelated"),
            ("9d5aaf128f36a4b58fdff617434b3fb114dbbd19", "b" * 40),
            ("version: 0.9.125", "version: 0.9.124"),
        ):
            with self.subTest(original=original), patch.object(Preparation, "run") as hook:
                self.card.write_text(self.official.replace(original, wrong), encoding="utf-8")
                row = self.result("install")
                self.assertEqual(row["status"], "failed", row)
                self.assertEqual(row["code"], "graphify_source", row)
                self.assertFalse(self.installed.exists())
                hook.assert_not_called()


@pytest.mark.level("integration")
class GraphifyBindingTests(unittest.TestCase):
    def test_commented_cli_alternatives_use_project_launcher(self) -> None:
        hook = runpy.run_path(str(HOOK))
        upstream = (
            '# or: graphify query "QUESTION" --dfs --budget 3000\n'
            "# or with custom dir: graphify export obsidian --dir ~/vaults/my-project\n"
            "# graphify update deleted it along with the re-extracted code file it\n"
        )
        self.assertEqual(
            hook["bind_commands"](upstream),
            '# or: "$GRAPHIFY_CLI" query "QUESTION" --dfs --budget 3000\n'
            '# or with custom dir: "$GRAPHIFY_CLI" export obsidian --dir ~/vaults/my-project\n'
            "# graphify update deleted it along with the re-extracted code file it\n",
        )

    def test_unreviewed_upstream_fails_before_writing_the_skill(self) -> None:
        hook = runpy.run_path(str(HOOK))
        with TemporaryDirectory(prefix="graphify binding ") as temp:
            stage = Path(temp)
            skill = skill_directory(stage)
            skill.mkdir()
            upstream = b"# Unexpected upstream content\n"
            (skill / "SKILL.md").write_bytes(upstream)
            with self.assertRaisesRegex(IntegrationError, "upstream contents changed at SKILL.md"):
                hook["bind"](stage, "0.9.125", "9d5aaf128f36a4b58fdff617434b3fb114dbbd19")
            self.assertEqual((skill / "SKILL.md").read_bytes(), upstream)
            self.assertEqual(list(skill.iterdir()), [skill / "SKILL.md"])

    @unittest.skipUnless(BASH and os.name != "nt", "Requires Bash and POSIX launchers")
    def test_discovered_link_binds_both_executables_after_candidate_rename(self) -> None:
        assert BASH
        hook = runpy.run_path(str(HOOK))
        with TemporaryDirectory(prefix="graphify runtime ") as temp:
            workspace = Path(temp).resolve()
            project = workspace / "project one"
            parent = project / ".factory/integrations/graphify"
            candidate = parent / ".transaction" / "candidate"
            skill_directory(candidate).mkdir(parents=True)
            (skill_directory(candidate) / "SKILL.md").write_bytes(b"# Graphify\n")
            hook["write_project_env"](candidate)
            for binary in (launcher_path(candidate), python_path(candidate)):
                binary.parent.mkdir(parents=True)
                binary.write_text('#!/bin/sh\nprintf "%s\\n" "$0"\n', encoding="utf-8")
                binary.chmod(0o755)
            installed = candidate.rename(parent / "installed")
            alias = project / ".agents/skills/graphify"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(skill_directory(installed), target_is_directory=True)
            for outside in ("graphify", "python"):
                trap = workspace / outside
                trap.write_text("#!/bin/sh\nexit 77\n", encoding="utf-8")
                trap.chmod(0o755)
            env = {
                "PATH": str(workspace) + ":/usr/bin:/bin",
                "GRAPHIFY_SKILL_FILE": str(alias / "SKILL.md"),
            }
            body = (
                '. "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?; '
                'printf "%s\\n" "$PWD"; "$GRAPHIFY_CLI"; "$GRAPHIFY_PYTHON" -I -B'
            )
            runtime = subprocess.run(
                [BASH, "-c", body],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                runtime.stdout.splitlines(),
                [str(project), str(launcher_path(installed)), str(python_path(installed))],
            )
            python_path(installed).unlink()
            missing = subprocess.run(
                [BASH, "-c", body],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, "")
            self.assertIn(
                f"Graphify project executable is missing or unusable at {python_path(installed)}",
                missing.stderr,
            )
