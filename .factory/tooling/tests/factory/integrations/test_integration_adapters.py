"""Migration and link ownership preserve settings owned by the project."""

import unittest
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from factory.integrations import acpx, graphify, visibility
from factory.integrations.cli import component_result
from factory.integrations.contracts import Card, Skill, Source


@pytest.mark.level("integration")
class IntegrationAdapters(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory(prefix="factory integration adapters ")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name).resolve()

    def visibility_inputs(self) -> tuple[Path, Card, Card]:
        skill = self.project / ".factory/integrations/writing/installed"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(b"# Writing\n")
        source = Source(repository="https://example.invalid/writing", commit="a" * 40)
        shown = Card(source=source, skill=Skill(path=".", visible=True))
        hidden = Card(source=source, skill=Skill(path=".", visible=False))
        return skill, shown, hidden

    def test_acpx_replaces_only_command_and_reports_custom_field(self) -> None:
        settings = self.project / ".factory/factory.yaml"
        settings.parent.mkdir()
        registry = self.project / ".acpxrc.json"
        registry.write_bytes(b'{"agents": {"existing": {"argv": ["backend"]}}}\n')
        for command, conflict in ((acpx.LEGACY_COMMAND, False), ("~/custom-secret-path", True)):
            with self.subTest(conflict=conflict):
                old = (
                    f'acpx:\r\n  command: "{command}" # preserve\r\n'
                    "  connections: {custom: {command: backend}}\r\n"
                ).encode()
                settings.write_bytes(old)
                (edit,) = acpx.migrate(self.project)
                self.assertEqual(edit.expected, old)
                self.assertEqual(edit.field, "acpx.command")
                self.assertEqual(edit.conflict, conflict)
                self.assertEqual(
                    edit.content, old.replace(command.encode(), acpx.CLIENT_COMMAND.encode())
                )
                self.assertEqual(settings.read_bytes(), old)
        self.assertEqual(
            registry.read_bytes(), b'{"agents": {"existing": {"argv": ["backend"]}}}\n'
        )

    def test_graphify_retains_scope_rules_and_does_not_duplicate_exclusions(self) -> None:
        rules = self.project / ".graphifyignore"
        old = b"# Project rule\r\n/vendor/\r\n!vendor/config.yaml"
        rules.write_bytes(old)
        (edit,) = graphify.migrate(self.project)
        self.assertEqual(edit.expected, old)
        self.assertEqual(rules.read_bytes(), old)
        self.assertTrue(edit.content.startswith(old + b"\r\n"))
        for exclusion in graphify.EXCLUSIONS:
            self.assertIn(exclusion + b"\r\n", edit.content)
        rules.write_bytes(edit.content)
        self.assertEqual(graphify.migrate(self.project), ())

    def test_invalid_graphify_inventory_is_reported_as_a_source_failure(self) -> None:
        card = self.project / ".factory/integrations/graphify/integration.yaml"
        card.parent.mkdir(parents=True)
        card.write_text(
            "source:\n"
            "  repository: https://github.com/Graphify-Labs/graphify\n"
            "  package: graphifyy\n"
            "  version: 0.9.125\n"
            f"  commit: {'a' * 40}\n"
            "skill: {path: skills/graphify, visible: true}\n",
            encoding="utf-8",
        )
        for response in (b"[]", b'{"releases":{"0.9.126":[{}]}}'):
            with (
                self.subTest(response=response),
                patch("factory.integrations.graphify.fetch", return_value=response),
            ):
                row = component_result(
                    self.project, "graphify", graphify.GRAPHIFY, "update", None, None, False
                )
                self.assertEqual(row["status"], "source_unavailable")
                self.assertIn("PyPI", row["reason"])

    def test_visibility_reuses_skill_and_preserves_user_replacements(self) -> None:
        skill, shown, hidden = self.visibility_inputs()
        (skill / "references").mkdir()
        reference = skill / "references" / "guide.md"
        reference.write_bytes(b"# Guide\n")
        agents = ".agents/skills/writing"
        claude = ".claude/skills/writing"
        self.assertEqual(
            visibility.inspect(self.project, "writing", shown, skill)["links"],
            {agents: "missing", claude: "missing"},
        )
        self.assertFalse((self.project / ".agents").exists())
        link = self.project / agents
        other = self.project / claude
        self.assertEqual(
            visibility.sync(self.project, "writing", shown, skill)["links"],
            {agents: "linked", claude: "linked"},
        )
        for published in (link, other):
            self.assertEqual(
                (published / "references/guide.md").read_bytes(), reference.read_bytes()
            )
        self.assertEqual(
            visibility.sync(self.project, "writing", hidden, skill)["links"],
            {agents: "hidden", claude: "hidden"},
        )
        self.assertTrue(reference.is_file())
        self.assertEqual(
            visibility.sync(self.project, "writing", shown, skill)["links"],
            {agents: "linked", claude: "linked"},
        )
        link.unlink()
        link.mkdir()
        other.unlink()
        other.symlink_to(link, target_is_directory=True)
        self.assertEqual(
            visibility.sync(self.project, "writing", hidden, skill)["links"],
            {agents: "conflict", claude: "conflict"},
        )
        self.assertTrue(link.is_dir())
        self.assertEqual(other.resolve(), link)

    def test_visibility_undoes_first_link_when_second_host_cannot_publish(self) -> None:
        skill, shown, _ = self.visibility_inputs()
        receipt = skill.parent / ".skill-links.json"
        previous = b"{\n }\n"
        receipt.write_bytes(previous)
        agents = self.project / ".agents/skills/writing"
        claude = self.project / ".claude/skills/writing"
        symlink = Path.symlink_to

        def second_host_fails(
            path: Path, target: str | PathLike[str], target_is_directory: bool = False
        ) -> None:
            if path == claude:
                self.assertTrue(agents.is_symlink())
                raise PermissionError("Claude link denied")
            symlink(path, target, target_is_directory=target_is_directory)

        with (
            patch.object(Path, "symlink_to", second_host_fails),
            self.assertRaisesRegex(PermissionError, "Claude link denied"),
        ):
            visibility.sync(self.project, "writing", shown, skill)
        self.assertFalse((self.project / ".agents").exists())
        self.assertFalse((self.project / ".claude").exists())
        self.assertEqual(receipt.read_bytes(), previous)

    def test_visibility_restores_owned_link_when_second_host_cannot_hide(self) -> None:
        skill, shown, hidden = self.visibility_inputs()
        visibility.sync(self.project, "writing", shown, skill)
        agents = self.project / ".agents/skills/writing"
        claude = self.project / ".claude/skills/writing"
        previous_claude = visibility.identity(claude)
        unlink = Path.unlink

        def second_host_fails(path: Path, missing_ok: bool = False) -> None:
            if path == claude:
                self.assertFalse(agents.is_symlink())
                raise PermissionError("Claude unlink denied")
            unlink(path, missing_ok=missing_ok)

        with (
            patch.object(Path, "unlink", second_host_fails),
            self.assertRaisesRegex(PermissionError, "Claude unlink denied"),
        ):
            visibility.sync(self.project, "writing", hidden, skill)
        self.assertEqual(agents.resolve(), skill)
        self.assertEqual(visibility.identity(claude), previous_claude)
        self.assertEqual(
            visibility.inspect(self.project, "writing", shown, skill)["links"],
            {".agents/skills/writing": "linked", ".claude/skills/writing": "linked"},
        )
        self.assertEqual(
            visibility.sync(self.project, "writing", hidden, skill)["links"],
            {".agents/skills/writing": "hidden", ".claude/skills/writing": "hidden"},
        )

    def test_visibility_receipt_failure_restores_addition_and_preserves_existing_ownership(
        self,
    ) -> None:
        skill, shown, hidden = self.visibility_inputs()
        receipt = skill.parent / ".skill-links.json"
        agents = self.project / ".agents/skills/writing"
        claude = self.project / ".claude/skills/writing"
        visibility.sync(self.project, "writing", shown, skill)
        original = receipt.read_bytes()
        previous = (visibility.identity(agents), visibility.identity(claude))

        with (
            patch(
                "factory.integrations.visibility.os.replace",
                side_effect=PermissionError("Receipt denied"),
            ),
            self.assertRaisesRegex(PermissionError, "Receipt denied"),
        ):
            visibility.sync(self.project, "writing", hidden, skill)
        self.assertEqual((visibility.identity(agents), visibility.identity(claude)), previous)
        self.assertEqual(receipt.read_bytes(), original)

        claude.unlink()
        with (
            patch(
                "factory.integrations.visibility.os.replace",
                side_effect=PermissionError("Receipt denied"),
            ),
            self.assertRaisesRegex(PermissionError, "Receipt denied"),
        ):
            visibility.sync(self.project, "writing", shown, skill)
        self.assertEqual(visibility.identity(agents), previous[0])
        self.assertFalse(claude.is_symlink())
        self.assertEqual(receipt.read_bytes(), original)
