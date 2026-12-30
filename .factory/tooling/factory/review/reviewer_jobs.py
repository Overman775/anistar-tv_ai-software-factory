"""Build scoped Reviewer packets and route a named evidence question."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, NotRequired, cast

from pydantic import ConfigDict, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory.processes.records import Attempt, ProcessRun
from factory.project.contracts import Nonblank
from factory.project.review_definition import DIRECTIONS
from factory.review import command_execution, followup_checks, grouping, grouping_owner
from factory.review.command_plan import scenario_is_covered, stages_for
from factory.review.decisions import (
    Method,
    check_evidence,
    criterion_ids,
    decision_route,
    require_manifest,
    review_materials,
)
from factory.review.materials import CandidateMaterial
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import questions
from factory.review.protocol.shapes import Evidence
from factory.review.receipt_view import receipt_map, receipt_metadata
from factory.runtime.workflow_core import require

type Followup = Literal["targeted", "independent"]
type QuestionAction = Followup | Literal["closed", "open", "registered-check"]

MAIN = "reviewer-main"
FOLLOWUPS: tuple[Followup, ...] = ("targeted", "independent")
EVIDENCE_TASKS: dict[Method, str] = {
    "direct": "Compare the claim or actual output with the identified requirement or reference. "
    "Identify the values or conditions compared and the outcome.",
    "trace": "Follow the event to the named consumer and observable result. "
    "Cite the observed outcome or the source path that establishes it.",
    "cross-check": "Obtain expected behavior from a source or calculation independent of the "
    "assumption under review. Cite a pinned requirement or baseline source, explain the "
    "derivation, and cite the observed result separately.",
}


@with_config(ConfigDict(strict=True, extra="forbid"))
class TestSubject(TypedDict):
    check_id: Nonblank
    stage_id: Nonblank
    test: Nonblank
    followup_check_id: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class EvidenceQuestion(TypedDict):
    id: Nonblank
    criterion_id: Nonblank
    question: Nonblank
    expected_evidence: Nonblank
    method: Method
    evidence: list[Evidence]
    critical: bool
    test_subject: NotRequired[TestSubject]


@with_config(ConfigDict(strict=True, extra="forbid"))
class IndependentEvidence(TypedDict):
    source: Evidence
    method: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class QuestionAnswer(TypedDict):
    question_id: Nonblank
    criterion_id: Nonblank
    status: Literal["established", "open"]
    reason: Nonblank
    evidence: list[Evidence]
    independence: NotRequired[IndependentEvidence]
    need: NotRequired[Literal["reading", "execution", "independent-review", "unavailable"]]
    check_id: NotRequired[Nonblank]


class QuestionPlan(TypedDict):
    action: QuestionAction
    assignment: str | None
    reason: str
    question: EvidenceQuestion
    answer: NotRequired[QuestionAnswer]


class AnswerRecord(TypedDict):
    question: EvidenceQuestion
    answer: QuestionAnswer


QUESTION = TypeAdapter[EvidenceQuestion](EvidenceQuestion)
ANSWER = TypeAdapter[QuestionAnswer](QuestionAnswer)


def _receipts(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    keys = {check["id"] for check in manifest["checks"]}
    return {
        key: bucket[-1]
        for key, bucket in run.state.facts.get("checks", {}).items()
        if key in keys and bucket
    }


def _reader_input(run: ProcessRun, manifest: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    require_manifest(run, manifest)
    worker_rules = (
        CandidateMaterial(run, Path(run.subject["workspace"])).worker_rules()
        if "rules_policy" in run.subject
        else []
    )
    return {
        **review_materials(manifest),
        "dispatch": attempt.dispatch,
        "check_receipts": receipt_map(_receipts(run, manifest)),
        "profile": manifest["assignments"][0]["profile"],
        **({"worker_rules": worker_rules} if worker_rules else {}),
        **(
            {"review_rules": run.state.facts["rule_package"]}
            if "rule_package" in run.state.facts
            else {}
        ),
    }


def main_packet(run: ProcessRun, manifest: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    require(attempt.node == MAIN, "Main Review packet requires its own ticket")
    route = decision_route(run)
    verification = route["verification"]
    method = cast(Method, verification["value"]) if verification else None
    materials = _reader_input(run, manifest, attempt)
    if reading := grouping.reading_catalog(run):
        materials["reading"] = reading
        materials["owner_responses"] = grouping_owner.continuation(run)
    if layout := grouping.proposal_packet(run):
        materials.pop("diff", None)
        materials["grouping"] = layout
    return deepcopy(
        {
            **materials,
            "job": "main",
            "citation_corrections": {
                lens: sorted(findings)
                for lens, findings in run.state.facts.get("citation_corrections", {}).items()
            },
            "directions": {lens: questions(manifest, lens) for lens in DIRECTIONS},
            "route": route,
            **(
                {
                    "previous_review": previous["reference"]
                    if previous.get("prior_reference_visible")
                    else None,
                    "last_read": previous["last_read"],
                    "previous_findings": previous["open_prior_findings"],
                    "recheck_diff": previous["recheck_diff"],
                    "required_mutation_rechecks": previous["mutation_rechecks"],
                }
                if (previous := run.subject.get("previous_review")) is not None
                else {}
            ),
            "verification": {
                "method": method,
                "instruction": EVIDENCE_TASKS[method],
                "claim_and_evidence": verification["reason"],
                "source": verification["source"],
            }
            if method and verification
            else None,
        }
    )


def question_job_id(kind: Followup, question: EvidenceQuestion) -> str:
    return f"reviewer-{kind}:{question['id']}"


def validate_question(run: ProcessRun, manifest: dict[str, Any], value: object) -> EvidenceQuestion:
    require_manifest(run, manifest)
    question = QUESTION.validate_python(value)
    require(
        question["criterion_id"] in criterion_ids(manifest), "Unknown Review question criterion"
    )
    if test := question.get("test_subject"):
        require(
            any(check["id"] == test["check_id"] for check in manifest["checks"]),
            "Review test subject names a check outside the pinned plan",
        )
        require(
            any(
                stage["id"] == test["stage_id"] for stage in stages_for(manifest, test["check_id"])
            ),
            "Review test subject names a stage outside the pinned check",
        )
        if followup := test.get("followup_check_id"):
            require(
                any(check["id"] == followup for check in manifest.get("followup_checks", [])),
                "Follow-up check is unavailable in the accepted project policy",
            )
    check_evidence(run, manifest, question["evidence"])
    return question


def _validate_answer(
    run: ProcessRun, manifest: dict[str, Any], question: EvidenceQuestion, value: object
) -> QuestionAnswer:
    answer = ANSWER.validate_python(value)
    require(
        answer["question_id"] == question["id"]
        and answer["criterion_id"] == question["criterion_id"],
        "Review answer does not belong to the assigned question and criterion",
    )
    require(
        answer["status"] == "open"
        or (
            any(reference["kind"] != "requirement" for reference in answer["evidence"])
            and "need" not in answer
        ),
        "Established Review answer requires observed behavior or inspected implementation "
        "and no remaining evidence request",
    )
    test_subject = question.get("test_subject")
    optional = test_subject.get("followup_check_id") if test_subject else None
    primary = []
    for reference in answer["evidence"]:
        if optional and reference["kind"] == "tool" and reference["tool_id"] == optional:
            receipt = _followup(run, manifest, question)
            require(
                receipt is not None and reference["command_index"] < len(receipt["commands"]),
                "Follow-up evidence must cite the actual question's logged execution",
            )
        else:
            primary.append(reference)
    check_evidence(run, manifest, primary)
    independence = answer.get("independence")
    require(
        independence is None or independence["source"] in answer["evidence"],
        "Independent source must be cited in the answer",
    )
    if check_id := answer.get("check_id"):
        require(
            check_id == optional or check_id in {check["id"] for check in manifest["checks"]},
            "Review answer names a check outside the pinned plan",
        )
        if test := question.get("test_subject"):
            require(
                check_id in {test["check_id"], optional},
                "Review answer names a different test check",
            )
    return answer


def _answers(run: ProcessRun) -> dict[str, AnswerRecord]:
    return cast(dict[str, AnswerRecord], run.state.facts.get("review_question_answers", {}))


def record_answer(
    run: ProcessRun,
    manifest: dict[str, Any],
    question: object,
    attempt: Attempt,
    value: object,
) -> QuestionAnswer:
    assigned = validate_question(run, manifest, question)
    require(
        attempt.node == MAIN
        or attempt.node in {question_job_id(kind, assigned) for kind in FOLLOWUPS},
        "Review answer requires its assigned ticket",
    )
    answer = _validate_answer(run, manifest, assigned, value)
    record = AnswerRecord(question=assigned, answer=answer)
    key = f"{attempt.dispatch}:{assigned['id']}"
    answers = _answers(run)
    if key in answers:
        require(
            answers[key] == record, "Review ticket already has a different answer to this question"
        )
        return deepcopy(answers[key]["answer"])
    if assigned["method"] == "cross-check" and (basis := answer.get("independence")):
        require(
            _primary_basis(manifest, basis["source"]),
            "Cross-check basis must cite a pinned requirement or baseline source",
        )
    run.state.facts["review_question_answers"] = {**answers, key: deepcopy(record)}
    return answer


def _latest_answer(run: ProcessRun, question: EvidenceQuestion, node: str) -> QuestionAnswer | None:
    answers = _answers(run)
    for attempt in reversed(run.state.attempts.get(node, [])):
        record = answers.get(f"{attempt.dispatch}:{question['id']}")
        if record is not None and attempt.status == "done":
            require(
                record["question"] == question, "Review question ID already binds different input"
            )
            return record["answer"]
    return None


def _followup(
    run: ProcessRun, manifest: dict[str, Any], question: EvidenceQuestion
) -> dict[str, Any] | None:
    receipt = run.state.facts.get("followup_receipts", {}).get(question["id"])
    test_subject = question.get("test_subject")
    followup = test_subject.get("followup_check_id") if test_subject else None
    if receipt is None or followup is None:
        return None
    from factory.review.cycle_runtime import current_main

    main = current_main(run)
    saved = run.state.facts["cycle_questions"][question["id"]]
    if main is None or saved.get("main_dispatch") != main.dispatch:
        return None
    bound, check, namespace = followup_checks.bound_request(run, manifest, question)
    return command_execution.validate_current_receipt(
        Path(run.subject["workspace"]),
        bound,
        check,
        namespace,
        run.subject["tool_revision"],
        receipt,
    )


def _covered_test_command(
    run: ProcessRun, manifest: dict[str, Any], question: EvidenceQuestion, subject: TestSubject
) -> tuple[str, int] | None:
    if followup := _followup(run, manifest, question):
        tool_id = followup["tool_id"]
        if scenario_is_covered(followup, tool_id, subject["test"]):
            return str(tool_id), int(followup["stages"][0]["command_index"])
    check_id = subject["check_id"]
    receipt = _receipts(run, manifest).get(check_id)
    if receipt is None:
        return None
    checks = [check for check in manifest["checks"] if check["id"] == check_id]
    results, _, errors, _ = validate_tool_results([receipt], {**manifest, "checks": checks})
    audited = results.get(check_id)
    if (
        errors
        or not audited
        or audited["status"] != "PASS"
        or not scenario_is_covered(audited, subject["stage_id"], subject["test"])
    ):
        return None
    index = next(
        stage["command_index"] for stage in audited["stages"] if stage["id"] == subject["stage_id"]
    )
    return (check_id, index) if index is not None else None


def _primary_basis(manifest: dict[str, Any], source: Evidence) -> bool:
    if source["kind"] == "requirement":
        return True
    if source["kind"] == "source":
        return source["side"] == "old"
    return source["kind"] == "inspection" and source["path"] not in manifest["scope_files"]


def _enough(
    manifest: dict[str, Any],
    question: EvidenceQuestion,
    answer: QuestionAnswer,
) -> bool:
    if answer["status"] != "established":
        return False
    if question["method"] != "cross-check":
        return True
    if (independence := answer.get("independence")) is None:
        return False
    source = independence["source"]
    return _primary_basis(manifest, source) and any(
        reference != source for reference in answer["evidence"]
    )


def _test_evidence_missing(
    subject: TestSubject | None, selected: tuple[str, int] | None, answer: QuestionAnswer
) -> bool:
    if subject is None:
        return False
    claims = [reference for reference in answer["evidence"] if reference["kind"] == "tool"]
    return bool(claims or "check_id" in answer) and not (
        selected is not None
        and any((claim["tool_id"], claim["command_index"]) == selected for claim in claims)
    )


def plan_question(
    run: ProcessRun, manifest: dict[str, Any], question: object, assessment: object = None
) -> QuestionPlan:
    assigned = validate_question(run, manifest, question)

    def result(action: QuestionAction, reason: str) -> QuestionPlan:
        return {
            "action": action,
            "assignment": question_job_id(action, assigned)
            if action in ("targeted", "independent")
            else None,
            "reason": reason,
            "question": deepcopy(assigned),
        }

    def request(kind: Followup, reason: str) -> QuestionPlan:
        attempts = run.state.attempts.get(question_job_id(kind, assigned), [])
        if attempts and attempts[-1].status == "done":
            return result("open", "Assigned evidence check left the question open")
        return result(kind, reason)

    main_answer = (
        _validate_answer(run, manifest, assigned, assessment)
        if assessment is not None
        else _latest_answer(run, assigned, MAIN)
    )
    nodes = [question_job_id(kind, assigned) for kind in FOLLOWUPS]
    prior = [
        answer
        for answer in (main_answer, *(_latest_answer(run, assigned, node) for node in nodes))
        if answer is not None
    ]
    test = assigned.get("test_subject")
    selected = _covered_test_command(run, manifest, assigned, test) if test else None

    def execution(reason: str) -> QuestionPlan:
        if test and _followup(run, manifest, assigned):
            return request(
                "targeted", "Assess the registered command receipt and answer the question"
            )
        if test and selected is not None:
            return result(
                "open",
                f"Assess existing receipt {selected[0]} from stage "
                f"{test['stage_id'] if selected[0] == test['check_id'] else selected[0]} "
                f"for test {test['test']}",
            )
        if test and test.get("followup_check_id"):
            return result("registered-check", reason)
        return result("open", "No registered check applies to this Review question")

    for answer in prior:
        if _enough(manifest, assigned, answer) and not _test_evidence_missing(
            test, selected, answer
        ):
            return {**result("closed", answer["reason"]), "answer": deepcopy(answer)}
    if not prior:
        return result("open", "Await a grounded answer to this specific question")

    current = next(reversed(prior))
    need = current.get("need")
    depth = decision_route(run)["depth"]
    if need == "execution":
        return execution(current["reason"])
    if need == "independent-review" and depth == "high" and assigned["critical"]:
        return request("independent", current["reason"])
    if need == "reading" and depth in {"medium", "high"}:
        return request("targeted", current["reason"])
    if current["status"] == "established":
        if _test_evidence_missing(test, selected, current):
            return execution("Obtain a receipt for the exact assigned test and stage")
        return result("open", "Cross-check requires a pinned requirement or baseline source")
    return result("open", current["reason"])


def _check_main(main: Attempt) -> None:
    require(
        main.node == MAIN and main.status == "done" and main.handle,
        "Follow-up requires the completed main Review ticket and its session",
    )


def validate_session(
    run: ProcessRun, attempt: Attempt, handle: str, *, isolated: bool = False
) -> None:
    """Check the binding before dispatch or context delivery, including recovery."""
    if attempt.node.startswith("reviewer-targeted:") and not isolated:
        main = next(
            (
                prior
                for prior in reversed(run.state.attempts.get(MAIN, []))
                if prior.status == "done"
            ),
            None,
        )
        require(
            main and main.handle == handle,
            "Targeted Review must continue the main Reviewer session",
        )
        require(
            not any(
                prior.dispatch != attempt.dispatch
                and prior.handle == handle
                and prior.status in {"reserved", "running", "unknown"}
                for attempts in run.state.attempts.values()
                for prior in attempts
            ),
            "Main Reviewer session already has an active assignment",
        )
    elif isolated or attempt.node.startswith("reviewer-independent:"):
        require(
            all(
                prior.dispatch == attempt.dispatch or prior.handle != handle
                for attempts in run.state.attempts.values()
                for prior in attempts
            ),
            "Independent Review requires a fresh isolated session",
        )


def targeted_packet(
    run: ProcessRun,
    manifest: dict[str, Any],
    attempt: Attempt,
    question: object,
    main_attempt: Attempt,
    confirmed_findings: Sequence[dict[str, Any]],
    *,
    isolated: bool = False,
) -> dict[str, Any]:
    assigned = validate_question(run, manifest, question)
    require(attempt.node == question_job_id("targeted", assigned), "Wrong targeted Review ticket")
    _check_main(main_attempt)
    require(
        isolated or not attempt.handle or attempt.handle == main_attempt.handle,
        "Targeted Review must continue the main Reviewer session",
    )
    if attempt.handle:
        validate_session(run, attempt, attempt.handle, isolated=isolated)
    for finding in confirmed_findings:
        require(
            bool(finding.get("finding_id")) and bool(finding.get("evidence")),
            "Confirmed finding requires its original ID and evidence",
        )
        check_evidence(run, manifest, finding["evidence"])
    return deepcopy(
        {
            **_reader_input(run, manifest, attempt),
            "job": "targeted",
            "session": {"mode": "isolated", "inherit_history": False, "include_memory": False}
            if isolated
            else {"mode": "continue", "handle": main_attempt.handle},
            "question": assigned,
            "followup_check_receipt": receipt_metadata(receipt)
            if (receipt := _followup(run, manifest, assigned))
            else None,
            "confirmed_findings": list(confirmed_findings),
        }
    )


def independent_packet(
    run: ProcessRun,
    manifest: dict[str, Any],
    attempt: Attempt,
    question: object,
    main_attempt: Attempt,
) -> dict[str, Any]:
    assigned = validate_question(run, manifest, question)
    require(
        attempt.node == question_job_id("independent", assigned), "Wrong independent Review ticket"
    )
    require(
        assigned["critical"] and decision_route(run)["depth"] == "high",
        "Independent Review requires a critical high-depth question",
    )
    _check_main(main_attempt)
    if attempt.handle:
        require(
            attempt.handle != main_attempt.handle,
            "Independent Review requires a fresh isolated session",
        )
        validate_session(run, attempt, attempt.handle)
    return deepcopy(
        {
            **_reader_input(run, manifest, attempt),
            "job": "independent",
            "session": {"mode": "isolated", "inherit_history": False, "include_memory": False},
            "question": assigned,
        }
    )
