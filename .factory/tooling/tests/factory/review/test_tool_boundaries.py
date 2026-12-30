"""Review execution and rendering stay usable without global I/O patching."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.review.protocol.contracts import SCHEMA_VERSION
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import review_checks
from factory.review.render_review_report import render_report_text
from factory.review.run_tool_checks import EXCERPT_BYTES, collect_results, run_command
from tests.factory.review.test_cycle_checks import fixture


class ReviewBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = dict(
            schema_version=SCHEMA_VERSION,
            snapshot_id="d" * 64,
            review_id="r",
            mode="branch",
            base_sha="a" * 40,
            head_sha="b" * 40,
            scope_hash="c" * 64,
            checks=[{"id": "tests", "execution": {"argv": ["check"], "cwd": "."}}],
        )

    @pytest.mark.level("unit")
    def test_invalid_later_command_cannot_execute_earlier_command(self) -> None:
        calls: list[tuple[object, ...]] = []

        def record_call(*args: object) -> Any:
            calls.append(args)
            return {}

        with self.assertRaisesRegex(ValueError, "argv"):
            collect_results(
                self.manifest,
                "tests",
                [json.dumps({"argv": ["valid"]}), json.dumps({"argv": []})],
                run=record_call,
            )
        self.assertEqual([], calls)

    @pytest.mark.level("unit")
    def test_injected_runner_failure_cannot_be_reported_as_pass(self) -> None:
        def run(argv: list[str], cwd: Any, timeout_seconds: int) -> Any:
            return dict(
                argv=argv,
                cwd=cwd,
                exit_code=3,
                stdout_excerpt="",
                stderr_excerpt="failure",
                stdout_truncated=False,
                stderr_truncated=False,
            )

        result = collect_results(self.manifest, "tests", ['{"argv": ["check"]}'], run=run)
        self.assertEqual("FAIL", result["status"])
        self.assertEqual(self.manifest["scope_hash"], result["scope_hash"])
        self.assertEqual(3, result["commands"][0]["exit_code"])

    @pytest.mark.level("unit")
    def test_not_applicable_never_invokes_runner(self) -> None:
        result = collect_results(
            self.manifest,
            "deps",
            [],
            not_applicable_reason="No dependency changes",
            run=lambda *args: self.fail("Must not run"),
        )
        self.assertEqual("NOT_APPLICABLE", result["status"])
        self.assertEqual([], result["commands"])

    @pytest.mark.level("unit")
    def test_inconsistent_runner_result_is_rejected_before_publication(self) -> None:
        def run(argv: list[str], cwd: str, timeout_seconds: int) -> Any:
            return dict(
                argv=argv,
                cwd=cwd,
                exit_code=exit_code,
                error=error,
                stdout_excerpt="",
                stderr_excerpt="",
                stdout_truncated=False,
                stderr_truncated=False,
            )

        for exit_code, error in ((None, None), (0, "unavailable")):
            with (
                self.subTest(exit_code=exit_code, error=error),
                self.assertRaisesRegex(ValueError, "Invalid review command result"),
            ):
                collect_results(self.manifest, "tests", ['{"argv": ["check"]}'], run=run)

    @pytest.mark.level("unit")
    def test_composite_stage_without_declaration_cannot_enter_plan(self) -> None:
        profile = {
            "gates": [
                {
                    "at": ["code-review.complete"],
                    "checks": [
                        {
                            "id": "composite",
                            "kind": "static",
                            "level": "slice",
                            "execution": {"argv": [], "stages": ["unit"]},
                        }
                    ],
                }
            ]
        }
        manifest: dict[str, Any] = {
            "project_policy": {},
            "scope_files": [],
            "additional_checks": [],
        }
        with (
            patch("factory.review.protocol.plan.validate_snapshot", return_value=profile),
            self.assertRaisesRegex(
                ValueError, "composite stages require distinct active command declarations"
            ),
        ):
            review_checks(manifest)

    @pytest.mark.level("unit")
    def test_runner_cannot_report_a_different_command(self) -> None:
        def run(argv: list[str], cwd: str, timeout_seconds: int) -> Any:
            return dict(
                argv=["other"],
                cwd=cwd,
                exit_code=0,
                stdout_excerpt="",
                stderr_excerpt="",
                stdout_truncated=False,
                stderr_truncated=False,
            )

        with self.assertRaisesRegex(ValueError, "command differs from request"):
            collect_results(self.manifest, "tests", ['{"argv": ["check"]}'], run=run)

    @pytest.mark.level("integration")
    def test_missing_command_is_blocked_and_cannot_complete_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with fixture(overrides={"format": [str(Path(tmp) / "missing")]}) as f:
                result = f.run("check", "missing-command")
                self.assertEqual("BLOCKED", result["status"])
                self.assertIsNone(result["commands"][0]["exit_code"])
                self.assertTrue(Path(result["commands"][0]["stderr_path"]).is_file())
                report = Path(tmp) / "result.json"
                report.write_text(json.dumps(result), encoding="utf-8")
                _, counts, errors, failures = validate_tool_results([report], f.manifest)
                self.assertEqual(0, counts.get("check", 0))
                self.assertTrue(any("FileNotFoundError" in error for error in errors))
                self.assertEqual([], failures)

    @pytest.mark.level("integration")
    def test_failed_command_and_timeout_remain_distinct(self) -> None:
        timeout = [sys.executable, "-c", "import time; time.sleep(20)"]
        with fixture(
            overrides={"format": [sys.executable, "-c", "raise SystemExit(3)"], "unit": timeout}
        ) as f:
            result = f.run("check", "red-command")
            self.assertEqual("FAIL", result["status"])
            self.assertEqual(3, result["commands"][0]["exit_code"])
            self.assertEqual("NOT_RUN", result["stages"][1]["status"])
            self.assertEqual(["check"], validate_tool_results([result], f.manifest)[3])
        with fixture(overrides={"format": timeout}, timeout=1) as f:
            result = f.run("check", "expired-command")
            self.assertEqual("BLOCKED", result["status"])
            self.assertIn("TimeoutExpired", result["commands"][0]["error"])
            self.assertEqual("NOT_RUN", result["stages"][1]["status"])
            _, _, errors, failures = validate_tool_results([result], f.manifest)
            self.assertTrue(any("TimeoutExpired" in error for error in errors))
            self.assertEqual([], failures)

    @pytest.mark.level("integration")
    def test_full_output_persists_beyond_report_excerpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_command([sys.executable, "-c", 'print("x"*50000)'], tmp)
            self.assertIsNone(result["error"])
            self.assertTrue(result["stdout_truncated"])
            self.assertEqual(EXCERPT_BYTES, len(result["stdout_excerpt"]))
            self.assertEqual(50001, Path(result["stdout_path"]).stat().st_size)

    @pytest.mark.level("unit")
    def test_invalid_timeout_in_later_command_prevents_all_execution(self) -> None:
        calls: list[tuple[object, ...]] = []

        def record_call(*args: object) -> Any:
            calls.append(args)
            return {}

        for invalid in (
            {"argv": ["bad"], "timeout_seconds": 0},
            {"argv": ["bad"], "cwd": "bad\0path"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                collect_results(
                    self.manifest,
                    "tests",
                    ['{"argv":["ok"]}', json.dumps(invalid)],
                    run=record_call,
                )
        self.assertEqual([], calls)

    @pytest.mark.level("unit")
    def test_report_text_has_no_filesystem_effect(self) -> None:
        with patch.object(Path, "write_text", side_effect=AssertionError("Unexpected write")):
            text = render_report_text(
                {
                    "pipeline_status": "INCOMPLETE",
                    "code_verdict": None,
                    "errors": ["missing evidence"],
                }
            )
        self.assertIn("missing evidence", text)


if __name__ == "__main__":
    unittest.main()
