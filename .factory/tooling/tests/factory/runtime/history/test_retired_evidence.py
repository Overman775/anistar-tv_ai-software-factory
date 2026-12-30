"""Frozen shapes which stay readable after the verification agent is removed."""

from copy import deepcopy
from typing import Literal, cast

import pytest

from factory.checks.contracts import independent_observation_assessor
from factory.runtime.contracts import CheckEvidence, ReportRef
from factory.runtime.history.document import render
from factory.runtime.history.report_history import HistoricalReport, verify_document
from factory.runtime.state_io import parse_report_draft
from factory.runtime.workflow_core import Invalid, digest, graph_identity


def document() -> HistoricalReport:
    # Minimal form of the Tester observation published and verified on B.
    observation = {
        "id": "screen",
        "category": "acceptance",
        "criteria": ["AC-01"],
        "method": "Inspect label",
        "kind": "observation",
        "assessor": "tester",
    }
    return cast(
        HistoricalReport,
        {
            "assignment": {
                "task": {
                    "slice": "ui",
                    "source": "request",
                    "outcome": "Show label",
                    "reason": "Copy",
                    "risk": "low",
                    "kind": "fix",
                    "independent_review": False,
                    "scope": ["label.txt"],
                    "acceptance_ids": ["AC-01"],
                    "required_checks": [observation],
                },
                "source": {
                    "kind": "direct",
                    "execution_mode": "single_task",
                    "text": "Show label",
                    "snapshot": "Show label",
                    "content_hash": "content",
                    "hash": "source",
                    "acceptance": [
                        {
                            "id": "AC-01",
                            "applies_to": "global",
                            "requirement": "Visible label",
                            "verification": "Inspect label",
                        }
                    ],
                },
                "node": {
                    "id": "verify",
                    "task": "label",
                    "stage": "verify",
                    "agent": "tester",
                    "depends_on": [],
                },
                "agent": {"role": "tester", "profile": "old-tester"},
                "requirements": {
                    "allowed_checks": [observation],
                    "required_checks": [observation],
                    "gates": [],
                    "evidence_kinds": [],
                    "not_applicable_allowed": [],
                    "require_test_receipt": False,
                    "require_approval": False,
                    "require_writes_ready": False,
                    "require_evidence": True,
                },
                "policy_hash": "policy",
            },
            "report": {
                "run_id": "run-example",
                "dispatch_id": "attempt",
                "node_id": "verify",
                "source_hash": "source",
                "terminal": True,
                "outcome": "FAIL",
                "summary": "Incorrect label",
                "stage_result": "FAIL_CODE",
                "task_id": "label",
                "slice_id": "ui",
                "files": {},
                "checks": [{**observation, "result": "FAIL", "evidence": "label log"}],
                "findings": [
                    {
                        "id": "REV-1",
                        "status": "open",
                        "blocking": True,
                        "owner_role": "implementer",
                        "evidence": "label log",
                    }
                ],
            },
        },
    )


def reference(body: HistoricalReport) -> ReportRef:
    return {
        "run_id": "run-example",
        "node_id": "verify",
        "dispatch_id": "attempt",
        "path": ".factory/memory/history/run-example/reports/verify-attempt.md",
        "sha256": digest(render(body)),
        "content_identity": graph_identity(body),
    }


@pytest.mark.level("unit")
def test_historical_report_has_stable_bytes_and_keeps_its_original_subject() -> None:
    body = document()
    original = deepcopy(body)
    data = render(body)
    ref = reference(body)
    assert ref["sha256"] == "d2e545431dbdbc3cca2108f86a56de23dc523c9c4b3f1bf48f93f3ccdf6ac4b2"
    assert (
        ref["content_identity"]
        == "03bc4070fa949b3b5a49ba0172cb1eb1e73af84e7b3a75ae3880cff34c523b74"
    )
    loaded = verify_document(ref, data, body)
    assert loaded == original
    assert render(loaded) == data
    assert loaded["assignment"]["agent"] == {"role": "tester", "profile": "old-tester"}
    assert loaded["report"]["findings"][0]["status"] == "open"
    with pytest.raises(Invalid, match="Report reference digest mismatch"):
        verify_document(ref, data + b"x", body)
    with pytest.raises(Invalid, match="assignment identity mismatch"):
        verify_document({**ref, "dispatch_id": "other-attempt"}, data, body)


@pytest.mark.level("unit")
def test_retired_assessor_remains_a_fact_and_cannot_route_independent_work() -> None:
    body = document()
    loaded = verify_document(reference(body), render(body), body)
    observation = loaded["assignment"]["task"]["required_checks"][0]
    assert observation["kind"] == "observation" and observation["assessor"] == "tester"
    with pytest.raises(ValueError, match="explicit Judge or Verifier"):
        independent_observation_assessor(observation)
    del observation["assessor"]
    with pytest.raises(ValueError, match="explicit Judge or Verifier"):
        independent_observation_assessor(observation)


@pytest.mark.level("unit")
@pytest.mark.parametrize("assessor", ["judge", "verifier"])
def test_explicit_independent_observation_round_trips(
    assessor: Literal["judge", "verifier"],
) -> None:
    body = document()
    fact = cast(CheckEvidence, body["report"]["checks"][0])
    assert fact["kind"] == "observation"
    fact["assessor"] = assessor
    for checks in (
        body["assignment"]["task"]["required_checks"],
        body["assignment"]["requirements"]["required_checks"],
        body["assignment"]["requirements"]["allowed_checks"],
    ):
        check = checks[0]
        assert check["kind"] == "observation"
        check["assessor"] = assessor
    loaded = verify_document(reference(body), render(body), body)
    observation = loaded["assignment"]["task"]["required_checks"][0]
    assert observation["kind"] == "observation"
    assert independent_observation_assessor(observation) == assessor


@pytest.mark.level("unit")
def test_observation_cannot_carry_a_command_receipt() -> None:
    body = document()
    check = cast(CheckEvidence, body["report"]["checks"][0])
    assert check["kind"] == "observation"
    check["execution_id"] = "other-run-command"
    check["exit_code"] = 0
    # Even a self-consistent envelope cannot make a mixed fact a runner receipt.
    with pytest.raises(Invalid, match="Observation cannot contain a runner receipt"):
        verify_document(reference(body), render(body), body)
    draft = dict(body["report"])
    del draft["files"]
    with pytest.raises(Invalid, match="Observation cannot contain a runner receipt"):
        parse_report_draft(draft)
