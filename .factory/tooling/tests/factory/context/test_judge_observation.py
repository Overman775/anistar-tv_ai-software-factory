"""Regression for observation guidance in the initial Judge packet."""

from copy import deepcopy
from typing import Any

import pytest

from factory.checks.contracts import ObservationCheck
from factory.context import context
from factory.runtime.contracts import CheckEvidence
from factory.runtime.history.document import render
from factory.runtime.reports.acceptance import verify_results
from tests.factory.runtime import workflow_fixture


@pytest.mark.level("integration")
def test_judge_packet_without_project_checks_instructs_observation_copy(
    request: pytest.FixtureRequest,
) -> None:
    fixture = workflow_fixture.WorkflowFixture(request.addfinalizer)
    observation: ObservationCheck = {
        "id": "view",
        "category": "acceptance",
        "kind": "observation",
        "assessor": "judge",
        "criteria": ["AC-01"],
        "method": "Inspect the displayed label",
    }
    assignment = {
        "source": deepcopy(fixture.g["sources"]["request"]),
        "task": deepcopy(fixture.g["tasks"]["label"]),
        "node": {"stage": "review", "resources": [], "read": []},
        "finish_requirements": {"required_checks": [observation]},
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
    assert not any(
        item["path"].endswith("/contracts/common/check-execution.md") for item in instructions
    )
    judge = next(
        item["content"] for item in instructions if item["path"].endswith("/contracts/judge.md")
    )
    guidance = (
        "For each passing observation copy the assigned id, category, kind, assessor, "
        "criteria and method exactly into `checks[]`. Set `checks[].result` to PASS "
        "and supply current evidence as a string in `checks[].evidence`."
    )
    assert guidance in " ".join(judge.split())
    assert guidance.encode() in b" ".join(render(packet).split())
    assert packet["finish_requirements"]["required_checks"] == [observation]
    result: CheckEvidence = {
        "id": observation["id"],
        "category": observation["category"],
        "kind": observation["kind"],
        "assessor": "judge",
        "criteria": observation["criteria"],
        "method": observation["method"],
        "result": "PASS",
        "evidence": "Label matches.",
    }
    verify_results([observation], [result])
