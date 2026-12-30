"""Check report consistency without creating a ledger or a workspace."""

from unittest import TestCase

import pytest

from factory.runtime.reports.review_findings import consistent
from factory.runtime.state_io import parse_report


@pytest.mark.level("unit")
class ReportConsistencyTests(TestCase):
    def setUp(self) -> None:
        self.report = parse_report(
            {
                "run_id": "run-000000000001",
                "dispatch_id": "dispatch-1",
                "node_id": "write-label",
                "task_id": "label",
                "slice_id": "label",
                "source_hash": "source",
                "terminal": True,
                "outcome": "PASS",
                "summary": "Label corrected",
                "stage_result": "WRITES_READY",
                "files": {},
                "checks": [],
            }
        )

    def test_stage_and_verdict_must_match_outcome(self) -> None:
        consistent(self.report)
        for update, expected in (
            ({"stage_result": "FAIL_CODE"}, "Contradictory stage_result/outcome"),
            ({"stage_result": "BLOCKED_TOOL_ERROR"}, "Contradictory stage_result/outcome"),
            ({"verdict": "NEEDS_WORK"}, "Contradictory verdict/outcome"),
        ):
            with self.subTest(update=update):
                report = parse_report({**self.report, **update})
                with self.assertRaises(ValueError) as caught:
                    consistent(report)
                self.assertEqual(str(caught.exception), expected)

    def test_checks_requested_exception_requires_an_open_blocking_finding(self) -> None:
        requested = {
            **self.report,
            "node_id": "review-label",
            "outcome": "BLOCKED",
            "verdict": "NEEDS_WORK",
            "stage_result": "CHECKS_REQUESTED",
        }
        open_finding = {"id": "REV-1", "status": "open", "blocking": True}
        consistent(parse_report({**requested, "findings": [open_finding]}), review=True)
        for findings in (
            [],
            [{**open_finding, "blocking": False}],
            [{**open_finding, "status": "fixed"}],
        ):
            with self.subTest(findings=findings):
                report = parse_report({**requested, "findings": findings})
                with self.assertRaisesRegex(ValueError, "^Contradictory verdict/outcome$"):
                    consistent(report, review=True)
