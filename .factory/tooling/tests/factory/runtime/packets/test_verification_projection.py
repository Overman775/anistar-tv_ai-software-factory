from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from factory.checks.contracts import ExecutableCheck
from factory.runtime.command_worker import _registered_formatting_paths
from factory.runtime.commands.verification import Verification, capture, selected_tests
from factory.runtime.contracts import ExecutionReceipt, agent_key
from factory.runtime.contracts import TestSelection as SelectionEvidence
from factory.runtime.scheduling.assignment import implement_packet
from factory.runtime.scheduling.escalation import engine_repair
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture

_MARKER_CONTROLS = (
    ("with-skip", "filtered", 3, 2, 1, True),
    ("without-skipped-key", "filtered", 2, 2, None, True),
    ("unaccounted", "filtered", 3, 2, None, False),
)
_SUMMARY_CASES = (
    ("with-skip", "filtered", 2, 1, True),
    ("wrong-scope", "full", 2, 1, False),
    ("zero-completed", "filtered", 0, 3, False),
)
_MISSING_FILTERED_EVIDENCE = "Missing valid filtered test selection/completion evidence"


def _filtered_marker(
    scope: str, selected: int, completed: int, skipped: int | None
) -> dict[str, int | str]:
    marker: dict[str, int | str] = {"mode": scope, "selected": selected, "completed": completed}
    if skipped is not None:
        marker["skipped"] = skipped
    return marker


def _quality_summary(scope: str, completed: int, skipped: int) -> dict[str, object]:
    return {
        "suite": "unit",
        "scope": scope,
        "phase": "flutter-tests",
        "exit_code": 0,
        "completed_test_count": completed,
        "skipped_test_count": skipped,
        "passed": completed,
        "failures": 0,
        "errors": 0,
        "event_stream_complete": True,
        "event_stream_issues": [],
    }


class HistoricalProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = WorkflowFixture(self.addCleanup)
        self.f.require_fixture_review()
        self.f.init()
        self.f.start("write-label")
        self.f.ledger.finish("write-label", self.f.report("write-label"))
        verified = self.f.verify()
        self.assertEqual("PASS", verified["outcome"])
        self.f.start("review-label", "reviewer")
        self.state = self.f.ledger.read()
        # Replay old evidence in memory. The active ledger has no Tester assignment.
        predecessor = next(n for n in self.state["graph"]["nodes"] if n["id"] == "verify-label")
        predecessor["agent"] = "retired-tester"
        self.state["graph"]["agents"]["retired-tester"] = {"role": "tester", "profile": "tester"}
        saved = self.state["nodes"]["verify-label"]
        receipt = self.state["executions"][verified["receipts"]["behavior"]]
        report = deepcopy(self.state["nodes"]["write-label"]["report"])
        report["node_id"] = "verify-label"
        report["dispatch_id"] = receipt["dispatch_id"]
        report["stage_result"] = "VERIFIED"
        report["checks"] = [receipt["result"]]
        saved["report"] = report
        saved["report_ref"] = {
            **self.state["nodes"]["write-label"]["report_ref"],
            "node_id": "verify-label",
            "dispatch_id": receipt["dispatch_id"],
        }
        del saved["engine_verification"]

    @pytest.mark.level("integration")
    def test_mixed_verification_counts_stay_with_their_scope(self) -> None:
        report = self.state["nodes"]["verify-label"]["report"]
        receipt = self.state["executions"][report["checks"][0]["execution_id"]]
        receipt["verification"] = [
            {
                "suite": scope,
                "phase": "verify",
                "result": "PASS",
                "scope": scope,
                "counts": {"selected": count, "completed": count},
                "failures": [],
                "diagnostics": ["passing-name"],
            }
            for scope, count in [("filtered", 1), ("full", 2)]
        ]
        delivered = implement_packet(self.state, "review-label")["dependency_results"][
            "verify-label"
        ]
        facts = delivered["report"]["verification"]
        self.assertEqual(
            {"filtered": {"selected": 1, "completed": 1}, "full": {"selected": 2, "completed": 2}},
            {item["scope"]: item["counts"] for item in facts},
        )
        self.assertTrue(all(item["failures"] == [] and item["diagnostics"] == [] for item in facts))
        self.assertIn("report_ref", delivered)

    @pytest.mark.level("integration")
    def test_delivered_packets(self) -> None:
        for suite, failed, infra in (
            ("unit", 2, False),
            ("unit", 0, False),
            ("prepare", 0, True),
            ("analyze", 1, False),
        ):
            with self.subTest(suite=suite, failed=failed, infra=infra):
                directory = self.f.root / "build/quality" / f"{suite}-{failed}"
                directory.mkdir(parents=True, exist_ok=True)
                data = {
                    "suite": suite,
                    "scope": "filtered",
                    "phase": suite,
                    "exit_code": int(bool(failed)),
                    "started_at": datetime.now(UTC).isoformat(),
                    "completed_test_count": 50,
                    "skipped_test_count": 3,
                    "passed": 50 - failed,
                    "failures": failed,
                    "errors": 0,
                    "event_stream_complete": True,
                    "completed_tests": [f"passing-case-{i}" for i in range(48)],
                }
                (directory / "summary.json").write_text(json.dumps(data))
                cases = "".join(
                    f'<testcase name="broken-{i}"><failure>Expected true\ntest/widget_test.dart:42:9</failure></testcase>'
                    for i in range(failed)
                )
                (directory / "junit.xml").write_text("<testsuite>" + cases + "</testsuite>")
                if suite == "analyze":
                    (directory / "stage.log").write_text(
                        "error • Invalid assignment • lib/main.dart:9:2\n"
                    )
                log = self.f.root / "current.log"
                log.write_text(f"FAIL suite={suite} scope=filtered report={directory}\n")
                check = self.state["nodes"]["verify-label"]["report"]["checks"][0]
                receipt = self.state["executions"][check["execution_id"]]
                receipt["verification"] = capture(
                    log, self.f.root, time.time() - 10, result_format="anistar-quality"
                )
                receipt["status"] = "BLOCKED" if infra else "FAIL" if failed else "PASS"
                receipt["error"] = "TimeoutExpired: setup interrupted" if infra else None
                original = json.dumps(self.state["nodes"]["verify-label"]["report"], sort_keys=True)
                packet = implement_packet(self.state, "review-label")
                self.assertEqual(
                    original,
                    json.dumps(self.state["nodes"]["verify-label"]["report"], sort_keys=True),
                )
                predecessor = packet["dependency_results"]["verify-label"]
                self.assertIn("report_ref", predecessor)
                delivered = json.dumps(predecessor)
                self.assertNotIn("passing-case", delivered)
                details = predecessor["report"]["verification"][0]
                self.assertEqual(details["counts"]["passed"], 50 - failed)
                if failed:
                    self.assertIn("broken-0", delivered)
                    self.assertIn("test/widget_test.dart:42:9", delivered)
                if infra:
                    self.assertIn("TimeoutExpired", delivered)
                if suite == "analyze":
                    self.assertIn("lib/main.dart:9:2", delivered)
                self.assertEqual(
                    capture(log, self.f.root, time.time() + 10, result_format="anistar-quality")[0][
                        "result"
                    ],
                    "BLOCKED",
                )

    @pytest.mark.level("integration")
    def test_historical_record_does_not_read_current_build_artifacts(self) -> None:
        check = self.state["nodes"]["verify-label"]["report"]["checks"][0]
        del self.state["executions"][check["execution_id"]]
        packet = implement_packet(self.state, "review-label")
        delivered = packet["dependency_results"]["verify-label"]["report"]
        self.assertIn("unavailable", delivered["verification"][0]["diagnostics"][0])

    @pytest.mark.level("integration")
    def test_pre_execution_blocker_keeps_observation_without_structured_receipt(self) -> None:
        report = self.state["nodes"]["verify-label"]["report"]
        report["outcome"] = "BLOCKED"
        report["summary"] = "Device unavailable before execution"
        report["evidence"] = "Emulator transport refused the connection before tests started"
        self.state["executions"] = {}
        packet = implement_packet(self.state, "review-label")
        delivered = packet["dependency_results"]["verify-label"]
        self.assertIn("report_ref", delivered)
        self.assertEqual("BLOCKED", delivered["report"]["outcome"])
        self.assertIn(
            "Emulator transport refused the connection before tests started",
            "\n".join(delivered["report"]["verification"][0]["diagnostics"]),
        )

    @pytest.mark.level("integration")
    def test_non_tester_handoff_is_unchanged(self) -> None:
        predecessor = next(n for n in self.state["graph"]["nodes"] if n["id"] == "verify-label")
        self.state["graph"]["agents"][agent_key(predecessor)]["role"] = "generalist"
        packet = implement_packet(self.state, "review-label")
        report = packet["dependency_results"]["verify-label"]["report"]
        self.assertEqual(report["summary"], "Fixture result")
        self.assertTrue(report["checks"])
        self.assertNotIn("verification", report)


class VerificationCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def selected(
        self, log: Path, observations: list[Verification], *, structured: bool = False
    ) -> SelectionEvidence | None:
        spec: ExecutableCheck = {
            "id": "focused",
            "kind": "tests",
            "category": "project",
            "criteria": [],
            "method": "Focused suite",
            "execution": {
                "argv": [sys.executable],
                "cwd": ".",
                "timeout_seconds": 10,
                "mode": "filtered",
            },
        }
        if structured:
            spec["execution"]["result_format"] = "anistar-quality"
        selection, _ = selected_tests(log, spec, {}, observations)
        return selection

    @pytest.mark.level("integration")
    def test_filtered_selection_from_marker(self) -> None:
        cases = (
            *_MARKER_CONTROLS,
            ("wrong-scope", "full", 2, 2, None, False),
            ("empty", "filtered", 0, 0, None, False),
            ("skips-only", "filtered", 2, 0, 2, False),
        )
        for name, scope, selected, completed, skipped, accepted in cases:
            with self.subTest(case=name):
                log = self.root / f"{name}.log"
                marker = _filtered_marker(scope, selected, completed, skipped)
                log.write_text("FACTORY_TEST_SELECTION " + json.dumps(marker) + "\n")
                actual = self.selected(log, [])
                self.assertEqual(marker if accepted else None, actual)
        with self.subTest(case="missing-marker"):
            log = self.root / "unmarked.log"
            log.write_text("generic command output\n")
            self.assertIsNone(self.selected(log, []))

    @pytest.mark.level("integration")
    def test_filtered_selection_from_summary(self) -> None:
        for name, scope, completed, skipped, accepted in _SUMMARY_CASES:
            with self.subTest(case=name):
                directory = self.root / "build/quality" / name
                directory.mkdir(parents=True)
                log = self.root / f"{name}.log"
                started = time.time()
                unrelated_marker = json.dumps(_filtered_marker("filtered", 9, 9, None))
                log.write_text(
                    f"OK suite=unit scope={scope} report={directory}\n"
                    f"FACTORY_TEST_SELECTION {unrelated_marker}\n"
                )
                data = _quality_summary(scope, completed, skipped)
                data["started_at"] = datetime.now(UTC).isoformat()
                (directory / "summary.json").write_text(json.dumps(data))
                observations = capture(log, self.root, started, 0, result_format="anistar-quality")
                [observation] = observations
                self.assertEqual(
                    ("unit", scope, "flutter-tests"),
                    (observation["suite"], observation["scope"], observation["phase"]),
                )
                counts = observation["counts"]
                self.assertEqual(completed, counts["completed_test_count"])
                self.assertEqual(skipped, counts["skipped_test_count"])
                if completed:
                    self.assertTrue(observation["complete"])
                    self.assertEqual("PASS", observation["result"])
                else:
                    self.assertFalse(observation["complete"])
                    self.assertEqual("BLOCKED", observation["result"])
                    self.assertIn(
                        "Missing nonzero completed test count", observation["diagnostics"]
                    )
                expected = (
                    {"mode": "filtered", "selected": 3, "completed": 2, "skipped": 1}
                    if accepted
                    else None
                )
                self.assertEqual(expected, self.selected(log, observations, structured=True))

    @pytest.mark.level("integration")
    def test_registered_lint_captures_only_current_snapshot_formatting_facts(self) -> None:
        spec: ExecutableCheck = {
            "id": "current-tooling-lint",
            "kind": "static",
            "category": "project",
            "criteria": [],
            "method": "Run the fixture lint check.",
            "execution": {
                "argv": ["make", "lint"],
                "cwd": "factories/current",
                "timeout_seconds": 9,
            },
        }
        gate = {
            "id": "lint",
            "at": ["implement.verify"],
            "checks": [
                {
                    "id": spec["id"],
                    "kind": spec["kind"],
                    "method": spec["method"],
                    "execution": spec["execution"],
                    "level": "slice",
                }
            ],
        }
        ledger = Mock()
        ledger.read.return_value = {"config": {"_project": {"data": {"gates": [gate]}}}}
        prefix = "factories/current/src/.factory/"
        path = prefix + "tooling/factory/isolated_runs/cli.py"
        deleted = prefix + "tooling/deleted.py"
        modified = prefix + "tooling/modified.py"
        before = {path: "a" * 64, deleted: "DELETED", modified: "b" * 64}
        after = {**before, modified: "c" * 64}
        with patch.dict(os.environ, clear=True):
            paths = _registered_formatting_paths(ledger, spec, before, after)
            self.assertEqual(paths, {"tooling/factory/isolated_runs/cli.py": path})
            with patch.dict(os.environ, {"SUBJECT": "/different-subject"}):
                self.assertIsNone(_registered_formatting_paths(ledger, spec, before, after))
            untagged: ExecutableCheck = {**spec, "id": "different-check"}
            self.assertIsNone(_registered_formatting_paths(ledger, untagged, before, after))
            ledger.read.return_value = {"config": {"_project": {"data": {}}}}
            self.assertIsNone(_registered_formatting_paths(ledger, spec, before, after))
        log = self.root / "lint.log"
        log.write_text(
            "Error: untrusted prose must stay private\n"
            "unformatted: File would be reformatted\n"
            "  --> tooling/factory/isolated_runs/cli.py:51:19\n"
            "unformatted: File would be reformatted\n"
            "  --> tooling/deleted.py:20:10\n"
            "unformatted: File would be reformatted\n"
            "  --> tooling/modified.py:20:10\n"
            "unformatted: File would be reformatted\n"
            "  --> tooling/unassigned.py:20:10\n"
            "unformatted: File would be reformatted\n"
            "  --> /private/host/secret.py:20:10\n",
            encoding="utf-8",
        )
        [observed] = capture(log, self.root, time.time(), 2, formatting_paths=paths)
        self.assertEqual(observed["result"], "FAIL")
        self.assertEqual(observed["diagnostics"], [])
        self.assertEqual(
            observed["failures"],
            [
                {
                    "name": "ruff-format",
                    "diagnostic": "Ruff reports that this file would be reformatted.",
                    "path": path,
                    "location": f"{path}:51:19",
                }
            ],
        )
        self.assertEqual(
            capture(log, self.root, time.time(), 0, formatting_paths=paths)[0]["failures"], []
        )
        self.assertEqual(capture(log, self.root, time.time(), 2)[0]["failures"], [])

    @pytest.mark.level("integration")
    def test_generic_unittest_counts_and_failure_names(self) -> None:
        log = self.root / "unittest.log"
        log.write_text(
            "FAIL: test_widget (WidgetTests)\nRan 50 tests in 1.2s\nFAILED (failures=2)\n"
        )
        result = capture(log, self.root, time.time(), 1)[0]
        self.assertEqual(result["counts"]["passed"], 48)
        self.assertEqual(result["failures"][0]["name"], "test_widget (WidgetTests)")

    @pytest.mark.level("integration")
    def test_anistar_reports_with_spaces_and_static_success(self) -> None:
        directory = self.root / "build/quality/analyze with spaces"
        directory.mkdir(parents=True)
        (directory / "summary.json").write_text(
            json.dumps(
                {
                    "suite": "analyze",
                    "scope": "full",
                    "phase": "analyze",
                    "exit_code": 0,
                    "started_at": datetime.now(UTC).isoformat(),
                }
            )
        )
        log = self.root / "current.log"
        log.write_text(f"OK suite=analyze scope=full report={directory}\n")
        result = capture(log, self.root, time.time() - 10, 0, result_format="anistar-quality")[0]
        self.assertEqual(result["result"], "PASS")
        self.assertEqual(result["counts"], {})
        self.assertEqual(result["diagnostics"], [])

    @pytest.mark.level("integration")
    def test_generic_zero_incomplete_and_skipped_counts(self) -> None:
        log = self.root / "unittest.log"
        for text in ("No tests found\n", "Ran 0 tests in 0s\nOK\n", "Ran 3 tests in 1s\n"):
            with self.subTest(text=text):
                log.write_text(text)
                self.assertEqual(capture(log, self.root, time.time(), 0)[0]["result"], "BLOCKED")
        log.write_text("Ran 5 tests in 1s\nOK (skipped=2)\n")
        result = capture(log, self.root, time.time(), 0)[0]
        self.assertEqual(
            ("unittest", "unknown", True), (result["suite"], result["scope"], result["complete"])
        )
        self.assertEqual(
            result["counts"],
            {"selected": 5, "completed_test_count": 3, "skipped_test_count": 2, "passed": 3},
        )

    @pytest.mark.level("integration")
    def test_e2e_aggregate_does_not_double_count_child_suites(self) -> None:
        base = {
            "scope": "full",
            "phase": "flutter-tests",
            "exit_code": 0,
            "started_at": datetime.now(UTC).isoformat(),
            "completed_test_count": 2,
            "skipped_test_count": 0,
            "passed": 2,
            "failures": 0,
            "errors": 0,
            "event_stream_complete": True,
            "event_stream_issues": [],
        }
        root = self.root / "build/e2e"
        root.mkdir(parents=True)
        for name, data in (
            ("tv", {**base, "suite": "e2e:tv"}),
            ("mobile", {**base, "suite": "e2e:mobile"}),
            (
                "all",
                {
                    "scope": "full",
                    "status": "passed",
                    "runs": [{**base, "suite": "e2e:tv"}, {**base, "suite": "e2e:mobile"}],
                },
            ),
        ):
            directory = root / name
            directory.mkdir()
            (directory / "summary.json").write_text(json.dumps(data))
        log = self.root / "e2e.log"
        log.write_text(
            "".join(
                f"OK suite=e2e:{name} scope=full report={root / name}\n"
                for name in ("tv", "mobile", "all")
            )
        )
        results = capture(log, self.root, time.time() - 10, 0, result_format="anistar-quality")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["counts"]["passed"], 4)

    @pytest.mark.level("integration")
    def test_opted_in_missing_or_false_green_report_is_blocked(self) -> None:
        log = self.root / "missing.log"
        log.write_text("command exited successfully\n")
        self.assertEqual(
            capture(log, self.root, time.time(), 0, result_format="anistar-quality")[0]["result"],
            "BLOCKED",
        )
        self.assertEqual(capture(log, self.root, time.time(), 0)[0]["result"], "PASS")
        directory = self.root / "build/quality/contradictory"
        directory.mkdir(parents=True)
        base = {
            "suite": "unit",
            "scope": "full",
            "phase": "flutter-tests",
            "exit_code": 0,
            "started_at": datetime.now(UTC).isoformat(),
            "completed_test_count": 2,
            "passed": 1,
            "failures": 1,
            "errors": 0,
            "event_stream_complete": True,
        }
        for changes in (
            {},
            {"exit_code": "0"},
            {"completed_test_count": None},
            {"event_stream_complete": False},
        ):
            with self.subTest(changes=changes):
                (directory / "summary.json").write_text(json.dumps({**base, **changes}))
                log.write_text(f"OK suite=unit scope=full report={directory}\n")
                self.assertEqual(
                    capture(log, self.root, time.time() - 10, 0, result_format="anistar-quality")[
                        0
                    ]["result"],
                    "BLOCKED",
                )

    @pytest.mark.level("integration")
    def test_real_flutter_failure_protocol_supplies_assertion_and_location(self) -> None:
        directory = self.root / "build/quality/goldens-protocol"
        directory.mkdir(parents=True)
        data = {
            "suite": "goldens",
            "scope": "full",
            "phase": "flutter-tests",
            "exit_code": 1,
            "started_at": datetime.now(UTC).isoformat(),
            "completed_test_count": 50,
            "passed": 48,
            "failures": 2,
            "errors": 0,
            "event_stream_complete": True,
        }
        (directory / "summary.json").write_text(json.dumps(data))
        (directory / "junit.xml").write_text(
            '<testsuite><testcase name="broken"><error>Test failed. See exception logs above.</error></testcase></testsuite>'
        )
        events = [
            {"type": "suite", "suite": {"id": 0, "path": "/project/test/widget_test.dart"}},
            {"type": "testStart", "test": {"id": 5, "name": "passing-name", "suiteID": 0}},
            {"type": "print", "testID": 5, "message": "Do not deliver this passing case"},
            {
                "type": "testStart",
                "test": {
                    "id": 7,
                    "name": "broken",
                    "suiteID": 0,
                    "root_line": 24,
                    "root_url": "file:///project/test/widget_test.dart",
                    "url": "package:flutter_test/src/widget_tester.dart",
                    "line": 174,
                },
            },
            {
                "type": "print",
                "testID": 7,
                "message": "The following TestFailure was thrown:\nExpected: exactly one matching candidate\nActual: Found 0 widgets\n#4 main (file:///project/test/widget_test.dart:36:5)",
            },
            {
                "type": "error",
                "testID": 7,
                "error": "Test failed. See exception logs above.",
                "stackTrace": "",
            },
        ]
        (directory / "flutter-events.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )
        log = self.root / "current.log"
        log.write_text(f"FAIL suite=goldens scope=full report={directory}\n")
        result = capture(log, self.root, time.time() - 10, 1, result_format="anistar-quality")[0]
        failure = result["failures"][0]
        self.assertEqual(failure["location"], "/project/test/widget_test.dart:36:5")
        self.assertEqual(failure["path"], "/project/test/widget_test.dart")
        self.assertIn("Expected: exactly one", failure["diagnostic"])
        self.assertNotIn("passing-name", json.dumps(result))

    @pytest.mark.level("integration")
    def test_failed_analyzer_info_and_format_paths_are_preserved(self) -> None:
        directory = self.root / "build/quality/static-diagnostics"
        directory.mkdir(parents=True)
        log = self.root / "current.log"
        for suite, message in (
            ("analyze", "info • Sort directives • lib/main.dart:24:1 • directives_ordering"),
            ("format-check", "Changed lib/widget.dart"),
        ):
            (directory / "summary.json").write_text(
                json.dumps(
                    {
                        "suite": suite,
                        "scope": "full",
                        "phase": suite,
                        "exit_code": 1,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
            )
            (directory / "stage.log").write_text(message + "\n")
            log.write_text(f"FAIL suite={suite} scope=full report={directory}\n")
            result = capture(log, self.root, time.time() - 10, 1, result_format="anistar-quality")[
                0
            ]
            self.assertEqual(result["diagnostics"], [message])

    @pytest.mark.level("integration")
    def test_duplicate_flutter_names_bind_only_to_failing_execution_ids(self) -> None:
        from factory.runtime.commands.verification import Failure, _enrich_failures

        directory = self.root / "duplicate-events"
        directory.mkdir()
        events = []
        for test_id, path, failed, line in (
            (1, "passing", False, 11),
            (2, "failure_a", True, 22),
            (3, "failure_b", True, 33),
        ):
            events.extend(
                [
                    {
                        "type": "testStart",
                        "test": {
                            "id": test_id,
                            "name": "shared name",
                            "root_url": f"file:///project/test/{path}.dart",
                            "root_line": 1,
                        },
                    },
                    {
                        "type": "print",
                        "testID": test_id,
                        "message": f"Expected: {path}\nActual: mismatch\n#4 main (file:///project/test/{path}.dart:{line}:5)",
                    },
                    {
                        "type": "testDone",
                        "testID": test_id,
                        "result": "failure" if failed else "success",
                        "skipped": False,
                    },
                ]
            )
        # A passing execution can finish last; it must not overwrite either failed location.
        events.append(
            {
                "type": "print",
                "testID": 1,
                "message": "Expected: passing late\n#4 main (file:///project/test/passing.dart:99:5)",
            }
        )
        (directory / "flutter-events.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )
        failures: list[Failure] = [
            {"name": "shared name", "diagnostic": "JUnit failure"},
            {"name": "shared name", "diagnostic": "JUnit failure"},
        ]
        _enrich_failures(directory, failures, time.time() - 10)
        self.assertEqual(
            [failure["location"] for failure in failures],
            ["/project/test/failure_a.dart:22:5", "/project/test/failure_b.dart:33:5"],
        )
        self.assertNotIn("passing", json.dumps(failures))
        ambiguous: list[Failure] = [
            {"name": "shared name", "diagnostic": "Unmatched JUnit identity"}
        ]
        _enrich_failures(directory, ambiguous, time.time() - 10)
        self.assertEqual(
            ambiguous, [{"name": "shared name", "diagnostic": "Unmatched JUnit identity"}]
        )


class EngineVerificationReceiptTests(unittest.TestCase):
    def register_behavior(self, fixture: WorkflowFixture) -> None:
        check = fixture.g["tasks"]["label"]["required_checks"][0]
        fixture.register_checks(
            {
                "id": check["id"],
                "kind": check["kind"],
                "method": check["method"],
                "level": "slice",
                "execution": check["execution"],
            }
        )

    @pytest.mark.level("integration")
    def test_expected_incomplete_report_blocks_canonical_receipt(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        execution = fixture.g["tasks"]["label"]["required_checks"][0]["execution"]
        execution["result_format"] = "anistar-quality"
        script = "print('OK suite=unit scope=full report=build/quality/missing')"
        execution["argv"] = [sys.executable, "-c", script]
        self.register_behavior(fixture)
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        verified = fixture.verify()
        result = fixture.ledger.read()["executions"][verified["receipts"]["behavior"]]["result"]
        self.assertEqual(result["result"], "BLOCKED")
        state = fixture.ledger.read()
        receipt = state["executions"][result["execution_id"]]
        self.assertEqual(receipt["status"], "BLOCKED")
        self.assertIn("evidence", receipt["error"] or "")

    @pytest.mark.level("integration")
    def test_correct_delivers_failed_verifier_to_author(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.config["_defaults"]["implementer"] = "middle-implementer"
        fixture.g["agents"]["author"]["profile"] = "middle-implementer"
        fixture.require_fixture_review()
        execution = fixture.g["tasks"]["label"]["required_checks"][0]["execution"]
        execution["argv"] = [
            sys.executable,
            "-c",
            "print('FAIL: test_widget (WidgetTests)\\n  File \"test/widget_test.py\", line 42\\nAssertionError: expected true\\nRan 50 tests in 1.2s\\nFAILED (failures=2)'); raise SystemExit(1)",
        ]
        self.register_behavior(fixture)
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        verified = fixture.verify()
        result = fixture.ledger.read()["executions"][verified["receipts"]["behavior"]]["result"]
        self.assertEqual("FAIL", result["result"])
        state = fixture.ledger.read()
        node = next(n for n in state["graph"]["nodes"] if n["id"] == "verify-label")
        repair = engine_repair(state, node)
        assert repair is not None
        fixture.ledger.correct(*repair)
        fixture.start("write-label", "corrected-author")
        history = fixture.ledger.packet("write-label")["correction"]["history"][0]
        self.assertIn(result["execution_id"], json.dumps(history))
        receipt = state["executions"][result["execution_id"]]
        failure = receipt["verification"][0]["failures"][0]
        self.assertIn("test_widget", failure["name"])
        self.assertEqual(failure["location"], "test/widget_test.py:42")
        self.assertIn("expected true", failure["diagnostic"])
        self.assertNotIn("tester", fixture.ledger.read()["sessions"])

    @pytest.mark.level("integration")
    def test_retired_assessor_is_refused_during_intake(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.require_fixture_review()
        fixture.g["tasks"]["label"]["required_checks"].append(
            {
                "id": "visible-unit",
                "kind": "observation",
                "assessor": "tester",
                "category": "acceptance",
                "criteria": ["AC-01"],
                "method": "Inspect the output unit",
            }
        )
        with self.assertRaisesRegex(Invalid, "independent|assessor"):
            fixture.init()

    @pytest.mark.level("integration")
    def test_filtered_marker_selection_is_persisted_and_invalid_runs_block(self) -> None:
        for name, scope, selected, completed, skipped, accepted in _MARKER_CONTROLS:
            with self.subTest(case=name):
                marker = _filtered_marker(scope, selected, completed, skipped)
                text = "FACTORY_TEST_SELECTION " + json.dumps(marker)
                receipt = self.filtered_receipt(f"print({text!r})")
                self.assertEqual("PASS" if accepted else "BLOCKED", receipt["status"])
                if accepted:
                    self.assertEqual(receipt["selection"], marker)
                    self.assertIsNone(receipt["error"])
                    counts = receipt["verification"][0]["counts"]
                    self.assertEqual(selected, counts["selected"])
                    self.assertEqual(completed, counts["completed_test_count"])
                    self.assertEqual(skipped or 0, counts["skipped_test_count"])
                else:
                    self.assertTrue((receipt["error"] or "").startswith(_MISSING_FILTERED_EVIDENCE))
                    self.assertNotIn("selection", receipt)

    @pytest.mark.level("integration")
    def test_missing_structured_summary_blocks_green_filtered_command(self) -> None:
        receipt = self.filtered_receipt(
            "print('OK suite=unit scope=filtered report=build/quality/missing')",
            result_format="anistar-quality",
        )
        self.assertEqual("BLOCKED", receipt["status"])
        self.assertNotIn("selection", receipt)
        self.assertIn("evidence", receipt["error"] or "")

    def filtered_receipt(
        self, script: str, *, result_format: str | None = None
    ) -> ExecutionReceipt:
        fixture = WorkflowFixture(self.addCleanup)
        execution = fixture.g["tasks"]["label"]["required_checks"][0]["execution"]
        execution.update(mode="filtered", argv=[sys.executable, "-c", script])
        if result_format is not None:
            execution["result_format"] = result_format
        self.register_behavior(fixture)
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        verified = fixture.verify()
        result = fixture.ledger.read()["executions"][verified["receipts"]["behavior"]]["result"]
        receipt = Ledger(fixture.root).read()["executions"][result["execution_id"]]
        self.assertEqual(0, result["exit_code"], (fixture.root / receipt["output"]).read_text())

        self.assertEqual(result, receipt["result"])
        return receipt
