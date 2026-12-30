"""Development checks bind the checked sources and preserve test discovery."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from devtools import checks, pytest_plugin
from devtools.subject import CHECKOUT, LOCKS, Subject, prepared_subject


class QualityTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_explicit_subject_equal_to_runner_is_still_staged(self) -> None:
        original = Subject(CHECKOUT, explicit=True)
        with tempfile.TemporaryDirectory() as directory:
            with prepared_subject(original, Path(directory)) as (staged, python):
                self.assertNotEqual(staged.factory, original.factory)
                self.assertEqual(staged.identity(), original.identity())
                self.assertTrue(Path(python).is_relative_to(staged.factory / ".venv"))

    @pytest.mark.level("integration")
    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_staging_preserves_delivery_links_without_following_their_targets(self) -> None:
        accepted = Subject(CHECKOUT)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = Subject(root / "candidate", explicit=True)
            for name in (*LOCKS, "factory/ocr-release.json"):
                target = candidate.tools / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(accepted.tools / name, target)
            external = root / "external"
            external.mkdir()
            (external / "probe.txt").write_text("outside the delivery", encoding="utf-8")
            (candidate.factory.parent / ".external").symlink_to(external, target_is_directory=True)
            (candidate.factory.parent / ".broken").symlink_to("missing-target")

            with prepared_subject(candidate, root) as (staged, _):
                self.assertEqual((staged.factory.parent / ".external").readlink(), external)
                self.assertEqual(
                    (staged.factory.parent / ".broken").readlink(), Path("missing-target")
                )
                self.assertEqual(staged.identity(), candidate.identity())

    @pytest.mark.level("integration")
    def test_delivery_identity_and_explicit_staging_include_common_lessons(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subject = Subject(root / "candidate", explicit=True)
            for name in (*LOCKS, "factory/ocr-release.json"):
                target = subject.tools / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(CHECKOUT / "src/.factory/tooling" / name, target)
            original = subject.identity()
            with prepared_subject(subject, root) as (staged, _python):
                self.assertEqual(staged.identity(), original)
                self.assertFalse((staged.checkout / "lessons").exists())
            lessons = subject.checkout / "lessons"
            lessons.mkdir()
            lesson = lessons / "control.md"
            lesson.write_text("one", encoding="utf-8")
            with_catalog = subject.identity()
            self.assertNotEqual(
                original["delivery_entries_sha256"], with_catalog["delivery_entries_sha256"]
            )
            self.assertEqual(Subject(subject.checkout).identity(), with_catalog)
            with self.assertRaisesRegex(ValueError, "changed during execution"):
                with prepared_subject(subject, root) as (staged, _python):
                    copied = staged.checkout / "lessons/control.md"
                    self.assertEqual(copied.read_text(encoding="utf-8"), "one")
                    self.assertEqual(staged.identity(), with_catalog)
                    copied.write_text("two", encoding="utf-8")
            lesson.write_text("two", encoding="utf-8")
            changed = subject.identity()
            self.assertNotEqual(
                with_catalog["delivery_entries_sha256"], changed["delivery_entries_sha256"]
            )
            self.assertEqual(with_catalog["source_sha256"], changed["source_sha256"])

    @pytest.mark.level("unit")
    def test_checks_clear_inherited_factory_binding_and_test_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                "FACTORY_ISOLATED_CONTROL": "unrelated-owner",
                "PYTEST_ADDOPTS": "--collect-only",
                "COVERAGE_FILE": "unrelated",
            },
        ):
            clean = checks.environment()
        self.assertNotIn("FACTORY_ISOLATED_CONTROL", clean)
        self.assertNotIn("PYTEST_ADDOPTS", clean)
        self.assertNotIn("COVERAGE_FILE", clean)

    @pytest.mark.level("integration")
    def test_source_discovery_discovers_new_files_and_ignores_local_integrations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subject = Subject(Path(directory))
            subject.tools.mkdir(parents=True)
            self.assertEqual([], subject.python_files())
            added = subject.tools / "new.py"
            added.touch()
            hook = subject.factory / "integrations/sample/.scripts/postinstall.py"
            hook.parent.mkdir(parents=True)
            hook.touch()
            for local in ("installed", ".backup-test", ".transaction-test", ".maintenance.lock"):
                vendor = subject.factory / "integrations/sample" / local / "vendor.py"
                vendor.parent.mkdir(parents=True)
                vendor.touch()
            self.assertEqual({added, hook}, set(subject.python_files()))

    @pytest.mark.level("integration")
    def test_source_identity_ignores_local_diagnostics_but_tracks_module(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subject = Subject(Path(directory))
            module = subject.tools / "factory/diagnostics/records.py"
            module.parent.mkdir(parents=True)
            module.write_text("original", encoding="utf-8")
            before = subject.identity()
            journal = subject.factory / "diagnostics/journal.sqlite3"
            journal.parent.mkdir(parents=True)
            journal.write_text("record", encoding="utf-8")
            self.assertEqual(before, subject.identity())
            module.write_text("changed", encoding="utf-8")
            self.assertNotEqual(before, subject.identity())

    @pytest.mark.level("integration")
    def test_package_preflight_rejects_files_missing_init(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tests = Path(directory) / "tests"
            group = tests / "group"
            group.mkdir(parents=True)
            module = group / "test_probe.py"
            module.touch()
            with self.assertRaisesRegex(ValueError, "test package missing __init__"):
                pytest_plugin.validate_packages(tests)
            for package in (tests, group):
                (package / "__init__.py").touch()
            pytest_plugin.validate_packages(tests)

    @pytest.mark.level("unit")
    def test_required_groups_count_only_collected_tests(self) -> None:
        with patch.object(pytest_plugin, "GROUPS", ("group",)):
            self.assertEqual(["group"], pytest_plugin.missing_groups({Path("extra/test_probe.py")}))
            self.assertEqual([], pytest_plugin.missing_groups({Path("group/test_probe.py")}))

    @pytest.mark.level("integration")
    def test_installed_tests_and_makefile_are_tracked_separately(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subject = Subject(Path(directory))
            subject.installed_tests.mkdir()
            before = subject.identity()
            (subject.checkout / "Makefile").write_text("all: lint\n", encoding="utf-8")
            (subject.installed_tests / "test_probe.py").write_text(
                "# installed\n", encoding="utf-8"
            )
            after = subject.identity()
            self.assertEqual(before["source_sha256"], after["source_sha256"])
            self.assertNotEqual(before["makefile_sha256"], after["makefile_sha256"])
            self.assertNotEqual(before["installed_tests_sha256"], after["installed_tests_sha256"])

    @pytest.mark.level("integration")
    def test_subject_tracks_root_entries_in_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subject = Subject(Path(directory))
            subject.factory.mkdir(parents=True)
            before = subject.identity()
            (subject.factory.parent / "Makefile").write_text("all: lint\n", encoding="utf-8")
            after = subject.identity()
            self.assertEqual(before["source_sha256"], after["source_sha256"])
            self.assertNotEqual(before["delivery_entries_sha256"], after["delivery_entries_sha256"])

    @pytest.mark.level("integration")
    def test_level_selection_preserves_parameters_and_distinguishes_skips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            tooling = root / "tooling"
            installed = root / "installed"
            tooling.mkdir()
            installed.mkdir()
            (tooling / "test_rules.py").write_text(
                """import pytest
@pytest.mark.level("unit")
@pytest.mark.parametrize("value", [0, 1], ids=["zero", "one"])
def test_rule(value):
    assert value in (0, 1)
""",
                encoding="utf-8",
            )
            (installed / "test_boundaries.py").write_text(
                """import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
import pytest

class TestBoundaries(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_sqlite(self):
        with closing(sqlite3.connect(":memory:")) as database:
            self.assertEqual((42,), database.execute("SELECT 42").fetchone())

    @pytest.mark.level("integration")
    def test_adapter(self):
        result = subprocess.run(
            [sys.executable, "-c", "import sys; print(sys.argv[1].upper())", "receipt"],
            check=True, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual("RECEIPT", result.stdout.strip())

    @pytest.mark.level("integration")
    @unittest.skip("fixture unavailable")
    def test_skip(self):
        raise AssertionError("skipped test executed")
""",
                encoding="utf-8",
            )
            required = {"FACTORY_CHECK_INSTALLED_TESTS": str(installed)}
            collected = _probe_levels(
                root,
                "--collect-only",
                "--factory-level",
                "unit",
                "tooling",
                "installed",
                **required,
            )
            self.assertEqual(0, collected.returncode, collected.stdout)
            self.assertIn("tooling/test_rules.py::test_rule[zero]", collected.stdout)
            self.assertIn("tooling/test_rules.py::test_rule[one]", collected.stdout)
            self.assertIn("3 deselected", collected.stdout)

            ran = _probe_levels(root, "--factory-level", "integration", "tooling", "installed")
            self.assertEqual(0, ran.returncode, ran.stdout)
            self.assertIn("2 passed, 1 skipped, 2 deselected", ran.stdout)
            self.assertIn("fixture unavailable", ran.stdout)

            missing = _probe_levels(root, "--factory-level", "unit", "tooling", **required)
            self.assertEqual(4, missing.returncode, missing.stdout)
            self.assertIn(f"no tests discovered in {installed}", missing.stdout)

            empty = _probe_levels(root, "--factory-level", "e2e", "tooling", "installed")
            self.assertEqual(4, empty.returncode, empty.stdout)
            self.assertIn("no tests discovered with level 'e2e'", empty.stdout)

    @pytest.mark.level("integration")
    def test_level_selection_rejects_invalid_items_before_deselection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_markers.py").write_text(
                """import pytest
@pytest.mark.level("unit")
def test_unit():
    pass

def test_absent():
    pass

@pytest.mark.level(name="integration")
def test_malformed():
    pass

@pytest.mark.level("unrecognized")
def test_unrecognized():
    pass

@pytest.mark.level("integration")
class TestInvalid:
    @pytest.mark.level("integration")
    def test_duplicate(self):
        pass

    @pytest.mark.level("e2e")
    def test_conflict(self):
        pass
""",
                encoding="utf-8",
            )
            result = _probe_levels(root, "--factory-level", "unit", "test_markers.py")
            self.assertEqual(4, result.returncode, result.stdout)
            for node in (
                "test_absent",
                "test_malformed",
                "test_unrecognized",
                "TestInvalid::test_duplicate",
                "TestInvalid::test_conflict",
            ):
                self.assertIn(f"test_markers.py::{node}:", result.stdout)

    @pytest.mark.level("integration")
    def test_level_selectors_reject_target_and_subject(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for settings, expected in (
                ({"TARGET": "test_missing.py", "SUBJECT": ""}, "TARGET applies only to make test"),
                ({"TARGET": "", "SUBJECT": directory}, "without SUBJECT"),
            ):
                with self.subTest(settings=settings):
                    # If argument validation regresses, the report overlap blocks real checks.
                    result = _run_subject_runner(
                        root,
                        "devtools.checks",
                        "test-unit",
                        REPORT_DIR=str(Path(__file__).parents[3]),
                        **settings,
                    )
                    self.assertEqual(1, result.returncode, result.stdout)
                    self.assertIn(expected, result.stdout)


def _probe_levels(root: Path, *args: str, **settings: str) -> subprocess.CompletedProcess[str]:
    return _run_subject_runner(
        root,
        "pytest",
        "-q",
        "-rs",
        "--noconftest",
        "-p",
        "no:cacheprovider",
        "-p",
        "devtools.pytest_plugin",
        "-o",
        "markers=level(name): test level",
        *args,
        **settings,
    )


def _run_subject_runner(
    root: Path, module: str, *args: str, **settings: str
) -> subprocess.CompletedProcess[str]:
    # The enclosing checker may come from a previous version of the subject.
    checkout = Path(__file__).parents[5]
    return subprocess.run(
        [sys.executable, "-s", "-B", "-P", "-m", module, *args],
        cwd=root,
        env={
            **checks.environment(),
            "PYTHONPATH": str(checkout),
            "PYTHONIOENCODING": "utf-8",
            **settings,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
