"""Validate task and report rules on controlled data."""

from copy import deepcopy
from unittest import TestCase

import pytest
from examples.example_workflow import proposal
from pydantic import TypeAdapter

from factory.checks.contracts import CheckSpec
from factory.runtime.contracts import CheckEvidence
from factory.runtime.reports.acceptance import check_plan, verify_results
from factory.runtime.transitions.revisions import preserve_task_guards
from factory.runtime.workflow_core import Invalid
from factory.tasks.contracts import Criterion, Task

LOCAL_CRITERION: Criterion = {
    "id": "AC-01",
    "applies_to": "global",
    "requirement": "Producer emits the local contract",
    "verification": "Inspect producer output",
}


@pytest.mark.level("unit")
class AcceptanceRuleTests(TestCase):
    def setUp(self) -> None:
        example = proposal()
        task = example["tasks"]["label"]
        task.pop("project_check_inputs", None)
        self.task = TypeAdapter(Task).validate_python(task)
        self.criteria = {
            criterion["id"]: criterion for criterion in example["sources"]["request"]["acceptance"]
        }

    def test_task_guard_blocks_each_weakened_obligation(self) -> None:
        before: Task = {**self.task, "risk": "high", "independent_review": True}
        preserve_task_guards(before, deepcopy(before))
        additional: CheckSpec = {
            "id": "review-input",
            "category": "project",
            "kind": "observation",
            "criteria": [],
            "method": "Inspect the consumer input",
        }
        stronger: Task = {
            **before,
            "required_checks": [*before["required_checks"], additional],
            "scope": [*before["scope"], "lib/consumer.dart"],
        }
        preserve_task_guards(before, stronger)
        cases: tuple[tuple[Task, str], ...] = (
            ({**before, "required_checks": []}, "Cannot remove or weaken required checks"),
            ({**before, "scope": []}, "Cannot remove verification scope"),
            ({**before, "risk": "low"}, "Cannot weaken risk assessment"),
            ({**before, "independent_review": False}, "Cannot remove independent review"),
        )
        for after, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(Invalid, f"^{expected}$"):
                    preserve_task_guards(before, after)

    def test_contributor_needs_local_checks_known_parent_and_provenance(self) -> None:
        task: Task = {
            **deepcopy(self.task),
            "acceptance_ids": [],
            "contributes_to_acceptance_ids": ["AC-01"],
            "local_acceptance_criteria": [LOCAL_CRITERION],
            "parent_plan_ref": "plan/CAP-01",
        }
        task["required_checks"][0]["criteria"] = ["local:AC-01"]
        check_plan(task, self.criteria)

        missing_provenance = deepcopy(task)
        del missing_provenance["parent_plan_ref"]
        cases: tuple[tuple[Task, str], ...] = (
            (
                {**task, "local_acceptance_criteria": []},
                "Missing task acceptance_ids or local contribution acceptance",
            ),
            (
                {**task, "contributes_to_acceptance_ids": ["AC-99"]},
                "Unknown task acceptance criterion",
            ),
            (missing_provenance, "Contribution needs parent plan provenance"),
        )
        for invalid, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ValueError, f"^{expected}$"):
                    check_plan(invalid, self.criteria)

    def test_plan_check_must_cover_each_parent_and_local_criterion(self) -> None:
        no_acceptance_check = deepcopy(self.task)
        check = no_acceptance_check["required_checks"][0]
        check["category"] = "project"
        check["criteria"] = []
        with self.assertRaisesRegex(ValueError, "^Acceptance criterion has no required check$"):
            check_plan(no_acceptance_check, self.criteria)

        task: Task = {**deepcopy(self.task), "local_acceptance_criteria": [LOCAL_CRITERION]}
        with self.assertRaisesRegex(ValueError, "^Acceptance criterion has no required check$"):
            check_plan(task, self.criteria)
        task["required_checks"][0]["criteria"].append("local:AC-01")
        check_plan(task, self.criteria)

    def test_required_results_match_their_declarations(self) -> None:
        specifications = self.task["required_checks"]
        [spec] = specifications
        check_id = spec["id"]
        result: CheckEvidence = {
            "id": check_id,
            "category": spec["category"],
            "kind": spec["kind"],
            "criteria": spec["criteria"],
            "method": spec["method"],
            "command": "label-regression",
            "cwd": ".",
            "exit_code": 0,
            "result": "PASS",
            "evidence": "Label matches the requested text",
        }
        verify_results(specifications, [result])
        cases: tuple[tuple[CheckEvidence, str], ...] = (
            ({**result, "id": "unrelated"}, "Undeclared check must be additional"),
            (
                {**result, "id": "unrelated", "category": "additional"},
                f"Missing required check results: {check_id}",
            ),
            (
                {
                    **result,
                    "category": "additional",
                    "resolution": {"disposition": "out_of_scope", "reason": "Skip this check"},
                },
                "Required check category changed",
            ),
            ({**result, "criteria": ["AC-99"]}, "Required check criteria changed"),
            ({**result, "method": "Unrelated test"}, "Required check method changed"),
            ({**result, "evidence": ""}, f"Required check not passed: {check_id}"),
        )
        for invalid, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ValueError, f"^{expected}$"):
                    verify_results(specifications, [invalid])

    def test_additional_failure_requires_a_resolution_for_an_executed_check(self) -> None:
        failed: CheckEvidence = {
            "id": "edge",
            "category": "additional",
            "kind": "tests",
            "command": "probe",
            "cwd": ".",
            "exit_code": 1,
        }
        not_run: CheckEvidence = {
            **failed,
            "resolution": {"disposition": "not_run", "reason": "Cannot rename an actual failure"},
        }
        for check in (failed, not_run):
            with self.subTest(resolution=check.get("resolution")):
                with self.assertRaisesRegex(
                    ValueError, "^Additional failure needs explicit resolution$"
                ):
                    verify_results([], [check])
        invalid_check: CheckEvidence = {
            **failed,
            "resolution": {
                "disposition": "invalid_check",
                "reason": "Probe used a nonexistent fixture",
            },
        }
        verify_results([], [invalid_check])
