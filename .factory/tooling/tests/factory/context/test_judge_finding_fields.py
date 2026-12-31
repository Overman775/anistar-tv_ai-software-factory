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
    assert any(item["path"].endswith("/contracts/judge.md") for item in instructions)
    shared = next(
        item["content"]
        for item in instructions
        if item["path"].endswith("/contracts/common/review-findings.md")
    )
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
    }
    rendered = b" ".join(render(packet).split())
    fragments = [block.split("```")[0] for block in shared.split("```json")[1:]]
    examples = []
    for fragment in fragments:
        assert b" ".join(fragment.encode().split()) in rendered
        examples.append(DRAFT.validate_python({**draft, **json.loads(fragment)}))

    findings = [item for part in examples for item in part.get("findings", [])]
    (finding,) = (item for item in findings if "task_id" not in item)
    (predecessor,) = (item for item in findings if "task_id" in item)
    assert {"id", "status", "blocking", "owner_role", "summary", "evidence"} == set(finding)
    assert finding["status"] == predecessor["status"] == "open"
    assert finding["blocking"] and predecessor["blocking"]
    assert finding["owner_role"] == predecessor["owner_role"] == "implementer"
    assert predecessor["owner_node_id"]
    (update,) = (item for part in examples for item in part.get("finding_updates", []))
    assert update["id"] == finding["id"] and update["status"] == "ready"

    with pytest.raises(ValidationError) as registry:
        DRAFT.validate_python({**draft, "review_findings": []})
    assert registry.value.errors()[0]["type"] == "extra_forbidden"
    for extras in (
        {"severity": "major"},
        {"fix": "replace"},
        {"severity": "major", "fix": "replace"},
    ):
        with pytest.raises(ValidationError) as error:
            DRAFT.validate_python({**draft, "findings": [{**finding, **extras}]})
        assert {item["loc"][-1] for item in error.value.errors()} == set(extras)
        assert all(item["type"] == "extra_forbidden" for item in error.value.errors())
