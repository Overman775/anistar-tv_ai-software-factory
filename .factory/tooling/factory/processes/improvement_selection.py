"""Bound, two-stage independent judgment over a pinned set of findings."""

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from factory.database.port import DatabaseBackend
from factory.database.provider import current_database
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.runtime import teacher
from factory.runtime.knowledge.teacher_models import ReviewOrigin, TeacherJob
from factory.runtime.retro.models import (
    Decision,
    Finding,
    FindingDecision,
    FindingHistory,
    Identifier,
    Revision,
    Text,
)
from factory.runtime.workflow_core import Invalid, graph_identity, require
from factory.runtime.workspace import checkout_ref


class SelectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InitialChoice(SelectionInput):
    finding_id: Identifier
    revision: Revision
    evidence: Text = Field(
        description="Copy one exact observations[].evidence value from this finding. Explain the observation in reason."
    )
    safeguard: Text
    keep_reason: Text
    cheapest_check: Text
    route: Literal[
        "selected", "lesson", "skipped", "deferred-limit", "awaiting-evidence", "waiting-related-pr"
    ]
    reason: Text
    advice_already_visible: bool


class InitialBallot(SelectionInput):
    choices: list[InitialChoice]


class FinalChoice(SelectionInput):
    finding_id: Identifier
    route: Literal[
        "selected", "lesson", "skipped", "deferred-limit", "awaiting-evidence", "waiting-related-pr"
    ]
    reason: Text
    changed_by: Text | None = None
    problem: Text | None = None
    success: Text | None = None
    control: Text | None = None
    lesson_action: Text | None = None
    related_finding_id: Identifier | None = None


class FinalBallot(SelectionInput):
    choices: list[FinalChoice]


def _history(root: Path, variant: str, finding_id: str) -> FindingHistory:
    history = current_database().retro.show(root, variant, finding_id)
    if history is None:
        raise Invalid(f"Finding is absent in the selected variant: {finding_id}")
    return history


def _by_decision(root: Path, variant: str, decision: Decision) -> list[Finding]:
    selected: list[Finding] = []
    while True:
        page = current_database().retro.list_findings(
            root, variant, decision=decision, limit=50, offset=len(selected)
        )
        selected.extend(page)
        if len(page) < 50:
            return selected


def _in_scope(root: Path, variant: str, finding: Finding, source: Path | None) -> bool:
    if source is None:
        return True
    decisions = _history(root, variant, finding.finding_id).decisions
    if not decisions:
        return False
    db = current_database()
    run_id = decisions[-1].run_id
    if not db.processes.exists(root, run_id):
        return False
    run = db.processes.get(root, run_id)
    return run.subject.get("variant") == variant and run.subject.get("intake", {}).get(
        "source"
    ) == str(source.resolve())


def ready(root: Path, variant: str, *, source: Path | None = None) -> list[str]:
    result = [
        f.finding_id
        for f in _by_decision(root, variant, "deferred-limit")
        if _in_scope(root, variant, f, source)
    ]
    for f in _by_decision(root, variant, "waiting-related-pr"):
        if not _in_scope(root, variant, f, source):
            continue
        last = _history(root, variant, f.finding_id).decisions[-1]
        if last.related_finding_id:
            dep = _history(root, variant, last.related_finding_id)
            for attempt in reversed(dep.attempts):
                event = attempt.last_pr_event
                if event is not None:
                    if event.status in {"closed-unmerged", "merged"}:
                        result.append(f.finding_id)
                    break
                if any(
                    update.status == "delivered"
                    and (update.reference or "").startswith("https://github.com/")
                    for update in attempt.updates
                ):
                    break
    return result


def eligible(
    root: Path, variant: str, finding_ids: list[str], *, reconsider: bool = False
) -> list[str]:
    result = []
    for key in dict.fromkeys(finding_ids):
        h = _history(root, variant, key)
        decided = {o for d in h.decisions for o in d.observation_ids}
        if (
            reconsider
            or not h.decisions
            or any(o.receipt.observation_id not in decided for o in h.observations)
        ):
            result.append(key)
    return result


def packet(root: Path, run: ProcessRun, dispatch: str) -> dict[str, Any]:
    attempt = engine.ticket(run, dispatch)
    require(attempt.role == "judge" and attempt.status == "running", "Need bound Judge assignment")
    context = run.subject["packets"]["judge"]
    items = []
    for key in run.state.facts["finding_ids"]:
        h = _history(root, run.subject["variant"], key)
        items.append(
            {
                "finding": h.finding.model_dump(exclude={"decision"}),
                "observations": [
                    {
                        "id": o.receipt.observation_id,
                        "source": o.report.source_id,
                        "episode": o.report.episode,
                        "evidence": o.report.evidence,
                        "symptom": o.report.symptom,
                        "outcome": o.report.outcome,
                        "presence": o.presence,
                        "effect": o.effect,
                    }
                    for o in h.observations
                ],
                "attempts": [a.model_dump(mode="json") for a in h.attempts],
            }
        )
    pin = run.subject["repository_pin"]
    result = {
        "run_id": run.run_id,
        "comparison": {"repository": pin["root"], "revision": pin["base"] or pin["head"]},
        "dispatch": dispatch,
        "context": context,
        "intake": run.subject["intake"],
        "findings": items,
    }
    if run.state.facts.get("preselection", {}).get("dispatch") == dispatch:
        result.update(
            preselection=run.state.facts["preselection"],
            retro_report=run.state.facts.get("report"),
            prior_decisions={
                k: [
                    d.model_dump(mode="json")
                    for d in _history(root, run.subject["variant"], k).decisions
                ]
                for k in run.state.facts["finding_ids"]
            },
            output_schema=FinalBallot.model_json_schema(),
        )
    else:
        result["output_schema"] = InitialBallot.model_json_schema()
    return result


def _check_set(keys: list[str], run: ProcessRun) -> None:
    require(
        len(keys) == len(set(keys)) and set(keys) == set(run.state.facts["finding_ids"]) and keys,
        "Judge must decide exactly once on every assigned finding",
    )


def preselect(
    root: Path, run: ProcessRun, dispatch: str, payload: dict[str, Any]
) -> dict[str, Any]:
    proposed = InitialBallot.model_validate(payload)
    _check_set([c.finding_id for c in proposed.choices], run)
    require(
        run.state.facts.get("preselection", {}).get("dispatch") != dispatch,
        "The independent decision is already recorded",
    )
    rows = {}
    for c in proposed.choices:
        h = _history(root, run.subject["variant"], c.finding_id)
        require(h.finding.revision == c.revision, "Finding changed; reread its evidence")
        require(
            c.evidence in {o.report.evidence for o in h.observations},
            "Need primary evidence from the assigned finding",
        )
        rows[c.finding_id] = {
            **c.model_dump(),
            "observations": [o.receipt.observation_id for o in h.observations],
        }
    run.state.facts["preselection"] = {"dispatch": dispatch, "choices": rows}
    return {"dispatch": dispatch, "action": "packet", "finding_ids": list(rows)}


def _capture_job(
    run: ProcessRun, finding_id: str, evidence: str, action: str, checkout: str | None
) -> TeacherJob:
    return TeacherJob(
        kind="retro",
        incident=f"{run.subject['variant']}/{finding_id}",
        review_origin=ReviewOrigin(
            run_id=run.run_id,
            project=run.subject["project"],
            variant=run.subject["variant"],
            source=run.subject["intake"]["source"],
        ),
        source=evidence,
        observation=action,
        checkout=checkout,
    )


def _capture(
    root: Path, run: ProcessRun, finding_id: str, evidence: str, action: str, checkout: str | None
) -> str:
    job = _capture_job(run, finding_id, evidence, action, checkout)
    job.user_instructions = teacher.owner_instructions(root)
    return teacher.enqueue(root, job)


def capture_results(root: Path, run: ProcessRun) -> list[dict[str, Any]]:
    """Project the bound Capture result, including approval in a later owner turn."""
    db = current_database()
    ballot = run.state.facts.get("selection") or {}
    events = {ballot["teacher_event"]} if ballot.get("teacher_event") else set()
    for choice in ballot.get("choices", []):
        finding_id = choice["finding_id"]
        if not ballot.get("teacher_event") and choice["route"] == "lesson":
            history = _history(root, run.subject["variant"], finding_id)
            for answer in history.decisions:
                if (
                    answer.run_id == run.run_id
                    and answer.decision == "selected"
                    and answer.reason == "Owner approved Capture"
                    and answer.evidence
                ):
                    job = _capture_job(
                        run,
                        finding_id,
                        answer.evidence,
                        choice["lesson_action"],
                        ballot["capture_checkout"],
                    )
                    events.add(job.key())
    results = [_capture_result(db, root, key) for key in sorted(events)]
    if event := (run.state.facts.get("effect") or {}).get("teacher_event"):
        results.append(_capture_result(db, Path(run.subject["intake"]["repository"]), event))
    return results


def _capture_result(db: DatabaseBackend, root: Path, key: str) -> dict[str, Any]:
    try:
        job = db.teacher.read(root, key)
    except (ValueError, OSError, LookupError) as exc:
        return {"event_id": key, "status": "unavailable", "reason": str(exc)}
    status = "completed" if job.done else "waiting" if job.waiting_for else "pending"
    return {
        "event_id": key,
        "status": status,
        "reason": job.resolution,
        "lessons": [change.model_dump() for change in job.changes if change.confirmed],
        "question": job.waiting_for,
        "question_key": job.question_key(key),
    }


def complete(root: Path, run: ProcessRun, dispatch: str, payload: dict[str, Any]) -> dict[str, Any]:
    ballot = FinalBallot.model_validate(payload)
    _check_set([c.finding_id for c in ballot.choices], run)
    before = run.state.facts.get("preselection", {})
    require(before.get("dispatch") == dispatch, "Record an independent choice on this ticket first")
    variant, intake = run.subject["variant"], run.subject["intake"]
    permitted = bool(intake.get("allow_capture"))
    chosen = [
        c for c in ballot.choices if c.route == "selected" or (c.route == "lesson" and permitted)
    ]
    require(len(chosen) <= 1, "At most one Implement or authorized Capture")
    rows = []
    for c in ballot.choices:
        first = before["choices"][c.finding_id]
        require(
            c.route == first["route"] or c.changed_by,
            "Explain the evidence that changed the choice",
        )
        if c.route == "selected":
            require(
                c.problem and c.success and c.control and intake["allowed_paths"],
                "Fix needs problem, success, control and approved write scope",
            )
        if c.route == "lesson":
            require(c.lesson_action, "Lesson requires a demonstrated action")
        if c.route == "deferred-limit":
            require(chosen, "Only defer for the limit when another item gets execution")
        if c.route == "waiting-related-pr":
            require(
                c.related_finding_id and c.related_finding_id != c.finding_id,
                "Name the finding with the prerequisite PR",
            )
        rows.append(
            (
                c.finding_id,
                first["revision"],
                FindingDecision(
                    request_id=dispatch,
                    run_id=run.run_id,
                    decision=c.route,
                    reason=c.reason,
                    evidence=first["evidence"],
                    related_finding_id=c.related_finding_id,
                    observation_ids=tuple(first["observations"]),
                ),
            )
        )
    current_database().retro.record_decisions(root, variant, rows)
    selected = chosen[0] if chosen else None
    result: dict[str, Any] = {
        "capture_checkout": checkout_ref(root),
        "choices": [c.model_dump(exclude_none=True) for c in ballot.choices],
        "selected": selected.model_dump(exclude_none=True) if selected else None,
    }
    if selected and selected.route == "lesson":
        assert selected.lesson_action is not None
        result["teacher_event"] = _capture(
            root,
            run,
            selected.finding_id,
            before["choices"][selected.finding_id]["evidence"],
            selected.lesson_action,
            result["capture_checkout"],
        )
    run.state.facts["selection"] = result
    if selected and selected.route == "selected":
        run.state.phase = "implementation"
    else:
        run.state.phase, run.state.terminal = "finished", "completed"
    return result


def _question(root: Path, variant: str, finding: Finding) -> dict[str, Any] | None:
    h = _history(root, variant, finding.finding_id)
    last = h.decisions[-1]
    run = current_database().processes.get(root, last.run_id)
    selection = run.state.facts.get("selection")
    if not selection or run.subject["intake"].get("allow_capture"):
        return None
    choice = next(c for c in selection["choices"] if c["finding_id"] == finding.finding_id)
    return {
        "run_id": run.run_id,
        "finding_id": finding.finding_id,
        "key": graph_identity([last.request_id, finding.finding_id, "capture"]),
        "question": "Передать Teacher?",
        "action": choice["lesson_action"],
        "source": last.evidence,
    }


def ballot_with_questions(
    root: Path, variant: str, run_id: str, result: dict[str, Any]
) -> dict[str, Any]:
    if "capture_checkout" not in result:
        return result
    pending = []
    for choice in result["choices"]:
        if choice["route"] != "lesson":
            continue
        h = _history(root, variant, choice["finding_id"])
        if h.finding.decision == "lesson" and h.decisions[-1].run_id == run_id:
            question = _question(root, variant, h.finding)
            if question:
                pending.append(question)
    return {**result, "questions": pending}


def questions(root: Path, variant: str, *, source: Path | None = None) -> list[dict[str, Any]]:
    return [
        q
        for f in _by_decision(root, variant, "lesson")
        if _in_scope(root, variant, f, source) and (q := _question(root, variant, f))
    ]


def reply_lesson(
    root: Path, variant: str, finding_id: str, key: str, allow: bool
) -> dict[str, Any]:
    h = _history(root, variant, finding_id)
    decision = next((d for d in h.decisions if d.request_id == key), None)
    route: Decision = "selected" if allow else "skipped"
    if decision is None:
        question = _question(root, variant, h.finding) if h.finding.decision == "lesson" else None
        require(
            question and question["key"] == key, f"Question is closed; current question: {question}"
        )
        assert question is not None
        decision = FindingDecision(
            request_id=key,
            run_id=question["run_id"],
            decision=route,
            reason="Owner approved Capture" if allow else "Owner declined Capture",
            evidence=question["source"],
        )
        current_database().retro.record_decision(
            root, variant, finding_id, h.finding.revision, decision
        )
    require(decision.decision == route, "Question already answered differently")
    event = None
    if allow:
        # An interrupted delivery can safely resume after the recorded consent.
        # A stale or racing answer must fail before a Teacher event exists.
        run = current_database().processes.get(root, decision.run_id)
        selection = run.state.facts["selection"]
        choice = next(c for c in selection["choices"] if c["finding_id"] == finding_id)
        require(choice["route"] == "lesson" and decision.evidence, "No authorized lesson source")
        assert decision.evidence is not None
        event = _capture(
            root,
            run,
            finding_id,
            decision.evidence,
            choice["lesson_action"],
            selection["capture_checkout"],
        )
    return {"key": key, "teacher_event": event}
