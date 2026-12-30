"""Regression for evidence types in the initial non-command Judge materials."""

from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from factory.checks.contracts import ObservationCheck
from factory.context import context
from factory.runtime.contracts import CheckEvidence
from factory.runtime.history.document import render
from factory.runtime.reports.acceptance import verify_results
from factory.runtime.state_io import DRAFT
from tests.factory.runtime import workflow_fixture


@pytest.mark.level("integration")
def test_initial_judge_materials_and_evidence_shapes(request: pytest.FixtureRequest) -> None:
    fixture = workflow_fixture.WorkflowFixture(request.addfinalizer)
    observation: ObservationCheck = {
        "id": "view",
        "category": "acceptance",
        "kind": "observation",
        "assessor": "judge",
        "criteria": ["AC-01"],
        "method": "Inspect the displayed label",
    }
    criterion = {"id": "criterion", "lens": "system-design", "question": "Check the label"}
    assignment = {
        "source": deepcopy(fixture.g["sources"]["request"]),
        "task": deepcopy(fixture.g["tasks"]["label"]),
        "node": {"stage": "review", "resources": [], "read": []},
        "finish_requirements": {"required_checks": [observation]},
    }
    with patch("factory.context.context.review_criteria", return_value=[criterion]):
        packet: dict[str, Any] = dict(
            context.build(
                fixture.config,
                fixture.root,
                fixture.config["_defaults"]["judge"],
                "judge",
                "implement",
                assignment,
            )
        )
    assert packet["project_policy"]["review_criteria"] == [criterion]
    assert packet["finish_requirements"]["required_checks"] == [observation]
    instructions = packet["instructions"]
    assert not any(
        item["path"].endswith("/contracts/common/check-execution.md") for item in instructions
    )
    judge = next(
        item["content"] for item in instructions if item["path"].endswith("/contracts/judge.md")
    )
    rendered = b" ".join(render(packet).split())
    for guidance in (
        "For an observation, `checks[].evidence` is a string.",
        "For each project review criterion, `review_checks[].evidence` is a nonblank string.",
    ):
        assert guidance in " ".join(judge.split())
        assert guidance.encode() in rendered

    check: CheckEvidence = {
        "id": observation["id"],
        "category": observation["category"],
        "kind": observation["kind"],
        "assessor": observation["assessor"],
        "criteria": observation["criteria"],
        "method": observation["method"],
        "result": "PASS",
        "evidence": "Label matches.",
    }
    verify_results([observation], [check])
    draft: dict[str, Any] = {
        "run_id": "run-1",
        "dispatch_id": "dispatch-1",
        "node_id": "review",
        "source_hash": "source-1",
        "terminal": True,
        "outcome": "PASS",
        "summary": "Reviewed the label.",
        "stage_result": "APPROVE",
        "verdict": "APPROVE",
        "checks": [check],
        "review_checks": [{"id": "criterion", "result": "PASS", "evidence": "Inspected."}],
        "criterion_assessments": {
            "AC-01": {"conclusion": "Label matches.", "receipts": ["execution-1"]}
        },
    }
    assert DRAFT.validate_python(draft)["criterion_assessments"]["AC-01"]["receipts"] == [
        "execution-1"
    ]
    for field in ("checks", "review_checks"):
        invalid = deepcopy(draft)
        invalid[field][0]["evidence"] = ["line one", "line two"]
        with pytest.raises(ValidationError) as error:
            DRAFT.validate_python(invalid)
        assert any(
            field in item["loc"] and "evidence" in item["loc"] for item in error.value.errors()
        )
    invalid = deepcopy(draft)
    invalid["review_checks"][0]["evidence"] = "  "
    with pytest.raises(ValidationError) as error:
        DRAFT.validate_python(invalid)
    assert any("evidence" in item["loc"] for item in error.value.errors())
    corrected = DRAFT.validate_python(draft)
    assert corrected["dispatch_id"] == "dispatch-1"
    assert corrected["verdict"] == "APPROVE"
