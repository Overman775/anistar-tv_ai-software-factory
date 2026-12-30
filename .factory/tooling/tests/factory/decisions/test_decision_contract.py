"""Core decision boundary: no services, uncertain answers cannot waive checks."""

from __future__ import annotations

import unittest
from typing import Any

import pytest

from factory.decisions.decision_contract import (
    preserve_obligations,
    validate_answer,
    validate_answers,
)
from factory.project.contracts import ProjectCheck, ProjectData
from factory.project.profile_rules import required_checks
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime import workflow_fixture


def answer(value: Any) -> dict[str, Any]:
    return {
        "probability": 0.9 if value else 0.1,
        "source": "agent:fixture",
        "reason": "Inspected changed files and dependency inputs",
    }


class DecisionContractTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_no_decisions_keeps_unconditional_checks(self) -> None:
        check: ProjectCheck = {
            "id": "test",
            "kind": "observation",
            "level": "slice",
            "method": "Verify behavior",
        }
        profile: ProjectData = {
            "id": "fixture",
            "decisions": [],
            "gates": [{"id": "work", "at": ["implement.work"], "checks": [check]}],
        }
        self.assertEqual(
            ["test"], [x["id"] for x in required_checks(profile, {"scope": ["app.py"]})]
        )
        self.assertEqual({}, validate_answers([], {}))

    @pytest.mark.level("unit")
    def test_agent_answers_work_without_provider_and_preserve_input(self) -> None:
        for value in (True, False):
            answers: dict[str, Any] = {"needed": answer(value)}
            results = validate_answers(
                [{"id": "needed", "question": "Required?", "type": "predicate"}], answers
            )
            self.assertIs(value, results["needed"]["value"])
            self.assertEqual({"needed": answer(value)}, answers)

    @pytest.mark.level("unit")
    def test_unresolved_failed_probabilistic_or_unjustified_answer_never_becomes_false(
        self,
    ) -> None:
        for value in [
            None,
            {"error": "timeout"},
            {"probability": 0.01},
            {"value": False, "reason": "legacy"},
            answer(False) | {"probability": None},
            answer(False) | {"source": ""},
            answer(False) | {"reason": " "},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_answer({"id": "needed", "question": "Required?"}, value)

    @pytest.mark.level("unit")
    def test_pending_definition_is_allowed_but_supplied_bad_answer_is_rejected(self) -> None:
        validate_answers([{"id": "later", "question": "Required?", "type": "predicate"}], {})
        with self.assertRaisesRegex(ValueError, "UNKNOWN"):
            validate_answers(
                [{"id": "later", "question": "Required?", "type": "predicate"}], {"later": {}}
            )
        with self.assertRaisesRegex(ValueError, "unknown policy"):
            validate_answers([], {"foreign": answer(True)})

    @pytest.mark.level("unit")
    def test_active_obligations_cannot_be_removed_or_weakened(self) -> None:
        definitions = [{"id": "needed", "question": "Required?", "type": "predicate"}]
        for before, after in [
            ({"needed": answer(True)}, {}),
            ({"needed": answer(False)}, {}),
            ({"needed": answer(True)}, {"needed": answer(False)}),
        ]:
            with self.subTest(before=before, after=after), self.assertRaises(ValueError):
                preserve_obligations(definitions, before, after)
        preserve_obligations(definitions, {"needed": answer(False)}, {"needed": answer(True)})
        preserve_obligations(definitions, {"needed": answer(True)}, {"needed": answer(True)})

    @pytest.mark.level("integration")
    def test_core_contract_uses_snapshot_and_validator_stays_fixed(self) -> None:
        for rel in [
            "contracts/common/decisions.md",
            "tooling/factory/decisions/decision_contract.py",
        ]:
            with self.subTest(rel=rel):
                f = workflow_fixture.WorkflowFixture(self.addCleanup)
                file = f.config_file(lambda c: None)
                f.config = load_config(file)
                f.init()
                f.claim("write-label")
                (file.parent / rel).write_text("changed")
                if rel.endswith(".py"):
                    with self.assertRaisesRegex(Invalid, "Executable configuration/tooling drift"):
                        f.ledger.packet("write-label")
                else:
                    self.assertNotIn(
                        "changed",
                        [x["content"] for x in f.ledger.packet("write-label")["instructions"]],
                    )
