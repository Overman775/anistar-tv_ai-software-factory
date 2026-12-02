"""Persist the addressed owner intervention for an open technical Review criterion."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from copy import deepcopy
from typing import Annotated, Any, Literal, cast

from pydantic import ConfigDict, Field, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory.processes.records import ProcessRun
from factory.review.grouping_records import Checkpoint, validate
from factory.runtime.contracts import Nonblank
from factory.runtime.workflow_core import graph_identity, require

FACT = "review_owner_questions"


@with_config(ConfigDict(strict=True, extra="forbid"))
class AttemptedCheck(TypedDict):
    action: Nonblank
    result: Nonblank
    evidence: list[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class OwnerQuestion(TypedDict):
    snapshot_id: Nonblank
    question_id: Nonblank
    criterion_id: Nonblank
    scenario: Nonblank
    need: Literal["access", "decision", "observation"]
    question: Nonblank
    attempted_checks: Annotated[list[AttemptedCheck], Field(min_length=1)]
    missing: Nonblank
    recommendation: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class OwnerAnswer(TypedDict):
    snapshot_id: Nonblank
    criterion_id: Nonblank
    scenario: Nonblank
    actor: Nonblank
    kind: Literal["access", "decision", "observation", "risk_accepted"]
    answer: Nonblank


class SavedAnswer(TypedDict):
    receipt: str
    response: OwnerAnswer


class SavedQuestion(TypedDict):
    id: str
    request: OwnerQuestion
    answers: list[SavedAnswer]


QUESTION = TypeAdapter(OwnerQuestion)
ANSWER = TypeAdapter(OwnerAnswer)
NEXT = {
    "awaiting_owner": "wait_for_owner",
    "access": "run_the_enabled_check",
    "decision": "apply_owner_decision",
    "observation": "assess_owner_observation",
    "risk_accepted": "technical_evidence_required",
}


def _questions(run: ProcessRun) -> dict[str, SavedQuestion]:
    return cast(dict[str, SavedQuestion], run.state.facts.get(FACT, {}))


def request(
    run: ProcessRun,
    value: object,
    *,
    snapshot: str,
    checkpoints: Mapping[str, Checkpoint],
    criteria: Collection[str],
    evidence: Collection[str],
) -> SavedQuestion:
    question = validate(QUESTION, value, "Invalid Review owner question")
    key = question["question_id"]
    require(question["snapshot_id"] == snapshot, "Review owner question snapshot differs")
    require(question["criterion_id"] in criteria, "Unknown Review owner criterion")
    identifier = "owner-" + graph_identity([snapshot, question["criterion_id"], key])
    saved = _questions(run)
    if previous := saved.get(identifier):
        require(previous["request"] == question, "Review owner question is already recorded")
        return deepcopy(previous)
    checkpoint = checkpoints.get(key)
    require(
        checkpoint is not None
        and checkpoint["group_id"] == "main"
        and checkpoint["outcome"] == "open",
        "An open technical Review checkpoint must ground the owner question",
    )
    references = {
        reference for attempt in question["attempted_checks"] for reference in attempt["evidence"]
    }
    require(
        references and references <= set(evidence),
        "Review owner question requires accepted evidence of attempted checks",
    )
    require(
        not any(item["request"]["question_id"] == key for item in saved.values()),
        "Review checkpoint already has an addressed owner question",
    )
    row: SavedQuestion = {"id": identifier, "request": question, "answers": []}
    run.state.facts[FACT] = {**saved, identifier: row}
    return deepcopy(row)


def answer(run: ProcessRun, identifier: str, value: object) -> SavedAnswer:
    saved = _questions(run).get(identifier)
    require(saved is not None, "Unknown Review owner question")
    assert saved is not None
    question = saved["request"]
    response = validate(ANSWER, value, "Invalid Review owner answer")
    require(
        (response["snapshot_id"], response["criterion_id"], response["scenario"])
        == (question["snapshot_id"], question["criterion_id"], question["scenario"]),
        "Review owner answer differs from the snapshot, criterion or scenario",
    )
    require(
        response["kind"] in {question["need"], "observation", "risk_accepted"},
        "Review owner answer does not address the requested intervention",
    )
    receipt = "owner-answer-" + graph_identity([identifier, response])
    if previous := next((row for row in saved["answers"] if row["receipt"] == receipt), None):
        return deepcopy(previous)
    row: SavedAnswer = {"receipt": receipt, "response": response}
    saved["answers"].append(row)
    return deepcopy(row)


def observation(run: ProcessRun, receipt: str, question_id: str, snapshot: str) -> bool:
    return any(
        record["receipt"] == receipt and record["response"]["kind"] == "observation"
        for question in _questions(run).values()
        if question["request"]["question_id"] == question_id
        and question["request"]["snapshot_id"] == snapshot
        for record in question["answers"]
    )


def status(run: ProcessRun, checkpoints: Mapping[str, Checkpoint]) -> list[dict[str, Any]]:
    rows = []
    for item in _questions(run).values():
        question = item["request"]
        checkpoint = checkpoints.get(question["question_id"])
        if checkpoint is None or checkpoint["outcome"] != "open":
            continue
        answer = item["answers"][-1]["response"]["kind"] if item["answers"] else None
        state = "awaiting_owner" if answer is None else answer
        rows.append(
            {
                **question,
                "id": item["id"],
                "state": state,
                "next_action": NEXT[state],
            }
        )
    return deepcopy(rows)


def blocking(run: ProcessRun, checkpoints: Mapping[str, Checkpoint]) -> list[dict[str, str]]:
    return [
        {
            "id": item["id"],
            "criterion_id": item["criterion_id"],
            "condition": item["missing"],
            "state": item["state"],
        }
        for item in status(run, checkpoints)
    ]


def continuation(run: ProcessRun) -> list[SavedQuestion]:
    """The main Reviewer can reload the accepted request and all owner replies."""
    return deepcopy(list(_questions(run).values()))
