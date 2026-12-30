"""Exercise the installed delegate and the normal rule probe with controlled project inputs."""

import json
import os
import subprocess
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.ocr import resolve_ocr
from factory.paths import FACTORY_ROOT
from factory.review import policy_import
from factory.review.path_policy import disk_reader, load_policy
from factory.review.rule_selection import Entry, FileSide, Rule, RuleMap, decode, resolve
from tests import CLI
from tests.ocr_fixture import provision


class PolicyImportTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_repeated_text_import_does_not_duplicate_an_extension(self) -> None:
        source = b"Upstream guidance.\n"
        for before, after in (
            ("Observe the result.", "Observe the result. Record the candidate path."),
            ("Observe the result in the log.", "Observe the result"),
            ("Observe the result.", "Capture the output."),
        ):
            with self.subTest(after=after):
                choice: policy_import.TextChoice = {
                    "source": "internal/config/template/prompts/behavior_system.md",
                    "section": "Investigation protocol",
                    "upstream_sha256": sha256(source).hexdigest(),
                    "current_local": before,
                    "accepted_adaptation": after,
                    "reason": "Apply the accepted version once.",
                }
                with patch.object(
                    policy_import,
                    "git_reader",
                    return_value=lambda _: b"# Investigation protocol\n" + source,
                ):
                    previous = f"# Local instructions\n\n{before}\n"
                    updated = policy_import._text(previous, [choice], Path("."), "upstream")
                    self.assertEqual(updated, f"# Local instructions\n\n{after}\n")
                    self.assertEqual(
                        policy_import._text(updated, [choice], Path("."), "upstream"), updated
                    )


class OcrDecodeTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_delegate_requires_a_system_rule_for_each_requested_file(self) -> None:
        row = {"source": "system", "pattern": "default", "rule": "Text", "files": ["one"]}
        valid = {"schema_version": "1", "groups": [row]}
        self.assertEqual(
            decode(json.dumps(valid).encode(), "1", ["one"], "ocr", []),
            {"one": Rule("ocr", "default", "built-in", "Text")},
        )
        for spec, message in (
            ({"schema_version": "0", "groups": [row]}, "does not use schema"),
            (
                {"schema_version": "1", "groups": [{**row, "source": "project"}]},
                "unexpected source",
            ),
            ({"schema_version": "1", "groups": [row, row]}, "duplicate path"),
            ({"schema_version": "1", "groups": []}, "did not cover"),
        ):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, message):
                decode(json.dumps(spec).encode(), "1", ["one"], "ocr", [])


class OcrRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="factory OCR rules ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / ".factory/project"
        self.project.mkdir(parents=True)
        (self.project / "instructions").mkdir()
        (self.project / "project.yaml").write_text("id: ocr-rules-fixture\n")
        (self.root / ".gitignore").write_text("/.factory/.ocr/\n")
        self.git("init", "-q")
        self.git("add", "--", ".gitignore", ".factory/project/project.yaml")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Accepted profile",
        )
        provision(self.root)

    def git(self, *args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(self.root), *args])

    def rules(self, path: str, *args: str) -> tuple[dict[str, Any], int]:
        done = subprocess.run(
            [*CLI, "review", "rules", "check", "--path", path, *args, "--json"],
            cwd=self.root,
            text=True,
            capture_output=True,
            check=False,
        )
        return json.loads(done.stdout), done.returncode

    @pytest.mark.level("integration")
    def test_working_order_partial_failure_and_future_paths(self) -> None:
        broad = '  - {paths: ["**/*.dart"], file: instructions/general.md}\n'
        narrow = '  - {paths: ["lib/refunds/**", "**/*.m"], file: instructions/payment.md}\n'
        (self.project / "instructions/general.md").write_text("General project rule\n")
        instruction = self.project / "instructions/payment.md"
        instruction.write_text("Payment project rule\n")
        rule_map = self.project / "review-rules.yaml"
        rule_map.write_text("rules:\n" + broad + narrow)
        path = "lib/refunds/future.dart"
        result, code = self.rules(path)
        self.assertEqual(0, code)
        self.assertEqual("name", result["basis"])
        self.assertFalse((self.root / path).exists())
        self.assertEqual(["ocr", "factory", "project"], [rule["layer"] for rule in result["rules"]])
        self.assertEqual("default", result["rules"][0]["pattern"])
        self.assertEqual("unmatched", result["rules"][1]["status"])
        self.assertEqual("**/*.dart", result["rules"][2]["pattern"])
        self.assertFalse(any("text" in rule for rule in result["rules"]))

        rule_map.write_text("rules:\n" + narrow + broad)
        result, code = self.rules(path, "--show-text", "project")
        self.assertEqual(0, code)
        self.assertEqual("lib/refunds/**", result["rules"][2]["pattern"])
        self.assertEqual("Payment project rule\n", result["rules"][2]["text"])
        self.assertNotIn("text", result["rules"][0])
        pending, code = self.rules("future.m")
        self.assertEqual(0, code)
        self.assertEqual("needs_file", pending["rules"][0]["status"])
        self.assertEqual("**/*.m", pending["rules"][2]["pattern"])
        self.assertFalse((self.root / "future.m").exists())

        closed, code = self.rules(".env.example", "--show-text", "project")
        self.assertEqual(0, code)
        self.assertEqual("excluded", closed["role"])
        self.assertEqual(0, closed["calls"])
        self.assertNotIn("rules", closed)
        instruction.unlink()
        partial, code = self.rules(path)
        self.assertEqual(1, code)
        self.assertEqual("⚠️ **Проверка неполная**", partial["heading"])
        self.assertEqual(1, partial["calls"])
        self.assertIn("instructions/payment.md", partial["rules"][2]["reason"])
        rule_map.write_text(
            "rules:\n" + broad + '  - {paths: ["lib/[abc"], file: instructions/payment.md}\n'
        )
        partial, code = self.rules(path)
        self.assertEqual(1, code)
        self.assertIn("rules[2].paths[1]", partial["rules"][2]["reason"])

    @pytest.mark.level("integration")
    def test_real_delegate_preserves_provenance_and_isolates_other_git_settings(self) -> None:
        sibling = self.root / "sibling"
        sibling.mkdir()
        subprocess.run(["git", "init", "-q", str(sibling)], check=True, capture_output=True)
        (sibling / ".opencodereview").mkdir()
        (sibling / ".opencodereview/rule.json").write_text(
            '{"rules":[{"path":"**","rule":"FOREIGN RULE TEXT"}]}'
        )
        matches = (
            Entry("**/*.dart", "instructions/first.md", "same text\n"),
            Entry("**/*.pyi", "instructions/second.md", "same text\n"),
        )
        inputs = [
            FileSide("lib/x.dart", "new", None),
            FileSide("lib/x.pyi", "new", None),
            FileSide(".github/workflows/check.yaml", "new", None),
            FileSide("source.m", "old", b"x = 1;\n"),
            FileSide("source.m", "new", b"\xef\xbb\xbf#import <Foundation/Foundation.h>\n"),
        ]
        install = resolve_ocr(self.root)
        with patch.dict(
            os.environ,
            {
                "GIT_DIR": str(sibling / ".git"),
                "GIT_WORK_TREE": str(sibling),
                "GIT_INDEX_FILE": str(sibling / ".git/index"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.bare",
                "GIT_CONFIG_VALUE_0": "true",
            },
        ):
            pack = resolve(
                install,
                inputs,
                [
                    ("ocr", lambda: RuleMap("built-in", install.version)),
                    ("factory", lambda: RuleMap("factory", "factory", matches)),
                    ("project", lambda: RuleMap("project", "project", matches[:1])),
                ],
            )
        text = pack["texts"]
        self.assertNotIn("FOREIGN RULE TEXT", str(pack))
        self.assertFalse((sibling / ".git/index").exists())
        shared = [key for key, value in text.items() if value == "same text\n"]
        self.assertEqual(1, len(shared))
        links = [row for row in pack["matches"] if row["text_sha256"] in shared]
        self.assertEqual(
            {
                ("factory", "lib/x.dart", "**/*.dart"),
                ("project", "lib/x.dart", "**/*.dart"),
                ("factory", "lib/x.pyi", "**/*.pyi"),
            },
            {(row["layer"], row["path"], row["pattern"]) for row in links},
        )
        system = {
            (row["path"], row["side"]): row for row in pack["matches"] if row["layer"] == "ocr"
        }
        self.assertNotEqual(
            system["source.m", "old"]["text_sha256"], system["source.m", "new"]["text_sha256"]
        )
        self.assertIn("PYTHON", text[system["lib/x.pyi", "new"]["text_sha256"]].upper())
        self.assertIn(
            "WORKFLOW", text[system[".github/workflows/check.yaml", "new"]["text_sha256"]].upper()
        )
        self.assertEqual(6, pack["calls"])

    @pytest.mark.level("integration")
    def test_project_policy_never_opens_other_secrets(self) -> None:
        (self.project / "review-filters.yaml").write_text(
            "include_patterns: ['.factory/.env.example', '**/.env.sample', '.private/.env.example']\n"
            "secret_patterns: ['.private/**']\n"
        )
        policy = load_policy(
            disk_reader(FACTORY_ROOT), disk_reader(self.root), ".factory/project/project.yaml"
        )
        for key in (
            ".ENV.local",
            "nested/.env.sample",
            ".private/.env.example",
            "nested/android/key.properties",
            "signing/debug.jks",
            "credentials/old.p12",
        ):
            self.assertTrue(policy.classify(key).secret, key)
        self.assertEqual("main", policy.classify(".factory/.env.example").role)
        self.assertEqual("test", policy.classify("nested/test/support/fixture.dart").role)
        self.assertEqual("main", policy.classify("tool/diagnostics/network_test.dart").role)
