"""Exercise the development stages against malformed source and check their evidence."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest

from devtools import checks
from devtools.subject import Subject
from factory import yaml_checks


@pytest.mark.level("integration")
class QualityTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="factory quality ")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.subject = Subject(root / "workspace")
        self.subject.tools.mkdir(parents=True)
        self.source = self.subject.tools / "probe.py"
        self.reports = root / "reports"

    def check(self, stages: list[str]) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return checks.check(stages, self.reports, self.subject)

    def stage_statuses(self) -> list[str]:
        result = json.loads((self.reports / "result.json").read_text(encoding="utf-8"))
        return [item["status"] for item in result["stages"]]

    def check_with_temporary_reports(self) -> tuple[int, str, list[Path]]:
        temporary = self.subject.checkout.parent / "temporary"
        temporary.mkdir()
        console = io.StringIO()
        with (
            contextlib.redirect_stdout(console),
            mock.patch.dict(os.environ, {"SUBJECT": "", "TARGET": "", "REPORT_DIR": ""}),
            mock.patch.object(checks, "CHECKOUT", self.subject.checkout),
            mock.patch.object(checks, "ready_dependencies"),
            mock.patch.object(tempfile, "tempdir", str(temporary)),
        ):
            status = checks.main(["lint"])
        return status, console.getvalue(), list(temporary.iterdir())

    def test_discovery_ignores_cached_python_yaml_and_tests(self) -> None:
        cache = self.subject.tools / ".pytest_cache"
        cache.mkdir()
        (cache / "cache.py").write_text("invalid ???", encoding="utf-8")
        (cache / "cache.yaml").write_text("invalid: [", encoding="utf-8")
        self.assertNotIn(cache / "cache.py", self.subject.python_files())
        self.assertNotIn(cache / "cache.yaml", yaml_checks.source_files(self.subject.factory))

    def test_source_digest_tracks_package_but_not_memory_state(self) -> None:
        package = self.subject.tools / "factory"
        package.mkdir()
        module = package / "example.py"
        module.write_text("before\n", encoding="utf-8")
        before = self.subject.identity()
        managed = self.subject.factory / ".python"
        managed.mkdir()
        (managed / "interpreter").write_text("local runtime", encoding="utf-8")
        self.assertEqual(before, self.subject.identity())
        memory = self.subject.factory / "memory"
        memory.mkdir()
        (memory / "run.json").write_text("state\n", encoding="utf-8")
        self.assertEqual(before, self.subject.identity())
        user = memory / "USER.md"
        user.write_text("private instructions", encoding="utf-8")
        self.assertEqual(before, self.subject.identity())
        user.unlink()
        folder = memory / "lessons/project"
        folder.mkdir(parents=True)
        (folder / "case.md").write_text("lesson", encoding="utf-8")
        self.assertNotEqual(before, self.subject.identity())
        (folder / "case.md").unlink()
        self.assertEqual(before, self.subject.identity())
        module.write_text("after\n", encoding="utf-8")
        self.assertNotEqual(before, self.subject.identity())

    def test_real_lint_failure_survives_a_passing_formatter_check(self) -> None:
        self.source.write_text("def broken() -> int:\n    return missing\n", encoding="utf-8")
        before = self.source.read_bytes()
        status, console, retained = self.check_with_temporary_reports()
        self.assertNotEqual(0, status)
        (reports,) = retained
        summary = reports / "result.json"
        result = json.loads(summary.read_text(encoding="utf-8"))
        self.assertEqual("FAIL", result["stages"][0]["status"])
        self.assertIn("lint: FAIL", console)
        self.assertIn("Undefined name", console)
        self.assertIn("TOTAL: FAIL", console)
        self.assertIn(str(summary), console)
        log = (reports / "lint.log").read_text(encoding="utf-8")
        self.assertRegex(log, r"F821|undefined-name")
        self.assertIn("Undefined name", log)
        self.assertIn("already formatted", log)
        self.assertEqual(before, self.source.read_bytes())

    def test_success_removes_temporary_reports_without_printing_a_path(self) -> None:
        self.source.write_text("answer = 42\n", encoding="utf-8")
        status, console, retained = self.check_with_temporary_reports()
        self.assertEqual(0, status)
        self.assertIn("TOTAL: PASS", console)
        self.assertNotIn("result.json", console)
        self.assertNotIn("already formatted", console)
        self.assertEqual([], retained)

    def test_real_type_error_and_corrected_source_are_checked_afresh(self) -> None:
        self.source.write_text('def broken() -> int:\n    return "wrong"\n', encoding="utf-8")
        self.assertNotEqual(0, self.check(["typecheck"]))
        self.assertIn(
            "[return-value]", (self.reports / "typecheck.log").read_text(encoding="utf-8")
        )
        self.source.write_text("def broken() -> int:\n    return 1\n", encoding="utf-8")
        self.assertEqual(0, self.check(["typecheck"]))
        self.assertEqual(["PASS"], self.stage_statuses())

    def test_yaml_failure_survives_a_passing_python_lint(self) -> None:
        profile = self.subject.factory / "project/project.yaml"
        profile.parent.mkdir()
        profile.write_text("id: sample\nid: duplicate\n", encoding="utf-8")
        self.source.write_text("answer = 1\n", encoding="utf-8")
        before = profile.read_bytes()
        self.assertNotEqual(0, self.check(["yaml", "lint"]))
        self.assertEqual(["FAIL", "PASS"], self.stage_statuses())
        self.assertIn("key-duplicates", (self.reports / "yaml.log").read_text(encoding="utf-8"))
        self.assertEqual(before, profile.read_bytes())

    def test_yaml_discovery_failure_is_reported_and_later_stage_still_runs(self) -> None:
        project = self.subject.factory / "project"
        project.mkdir()
        (project / "project.yaml").write_text("id: fixture\n", encoding="utf-8")
        external = self.subject.checkout.parent / "external"
        external.mkdir()
        (external / "invalid.yaml").write_text("invalid: [", encoding="utf-8")
        (project / "gates").symlink_to(external, target_is_directory=True)
        self.source.write_text("answer = 1\n", encoding="utf-8")
        self.assertNotEqual(0, self.check(["yaml", "lint"]))
        self.assertEqual(["FAIL", "PASS"], self.stage_statuses())
        self.assertIn("symlink", (self.reports / "yaml.log").read_text(encoding="utf-8"))
