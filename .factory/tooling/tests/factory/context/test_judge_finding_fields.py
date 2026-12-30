"""Regression for finding field guidance in the first Implement Judge packet."""

import json
from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from factory.context import context
from factory.runtime.history.document import render
from factory.runtime.state_io import DRAFT
from tests.factory.runtime import workflow_fixture


@pytest.mark.level("integration")
def test_initial_judge_packet_explains_strict_finding_fields(
    request: pytest.FixtureRequest,
) -> None:
    fixture = workflow_fixture.WorkflowFixture(request.addfinalizer)
    assignment = {
        "source": deepcopy(fixture.g["sources"]["request"]),
        "task": deepcopy(fixture.g["tasks"]["label"]),
        "node": {"stage": "review", "resources": [], "read": []},
    }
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
    instructions = packet["instructions"]
    judge = next(
        item["content"] for item in instructions if item["path"].endswith("/contracts/judge.md")
    )
    guidance = (
        "For each new open finding, including a blocking finding, put severity, file/line "
        "location, violated rule and concrete impact in `summary`. Put supporting source "
        "evidence and bounded fix in `evidence`. Do not add `severity` or `fix` properties."
    )
    assert guidance in " ".join(judge.split())
    assert guidance.encode() in b" ".join(render(packet).split())

    shared = next(
        item["content"]
        for item in instructions
        if item["path"].endswith("/contracts/common/review-findings.md")
    )
    examples = [json.loads(block.split("```")[0]) for block in shared.split("```json")[1:]]
    (local,) = (item for item in examples if item["status"] == "open" and "task_id" not in item)
    (predecessor,) = (item for item in examples if "task_id" in item and "owner_node_id" in item)
    finding = {
        "id": "REV-1",
        "status": "open",
        "blocking": True,
        "owner_role": "implementer",
        "summary": "Major: label.py:1 violates AC-01. The wrong label misleads readers.",
        "evidence": "The old label remains in label.py:1. Replace it with the requested label.",
    }
    draft: dict[str, Any] = {
        "run_id": "run-1",
        "dispatch_id": "dispatch-1",
        "node_id": "review",
        "source_hash": "source-1",
        "terminal": True,
        "outcome": "FAIL",
        "summary": "The label is incorrect.",
        "stage_result": "NEEDS_WORK",
        "verdict": "NEEDS_WORK",
        "findings": [finding],
    }
    assert set(local) == set(finding)
    for example in (finding, local, predecessor):
        assert DRAFT.validate_python({**draft, "findings": [example]})["findings"] == [example]
    for extras in (
        {"severity": "major"},
        {"fix": "replace"},
        {"severity": "major", "fix": "replace"},
    ):
        with pytest.raises(ValidationError) as error:
            DRAFT.validate_python({**draft, "findings": [{**finding, **extras}]})
        assert {item["loc"][-1] for item in error.value.errors()} == set(extras)
        assert all(item["type"] == "extra_forbidden" for item in error.value.errors())
