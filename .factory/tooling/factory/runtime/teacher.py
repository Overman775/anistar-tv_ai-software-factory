"""Deliver accepted-work and retrospective evidence to the harness-driven Teacher."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory import file_reader
from factory.context.context import accepted_bytes, accepted_path
from factory.database.provider import current_database
from factory.database.sqlite.adapter import installed_method, project_store, storage_lock
from factory.graphs.definition import load as load_definitions
from factory.graphs.definition import parse
from factory.locations import copy_grant
from factory.maintenance import reservation
from factory.paths import FACTORY_ROOT, PACKAGE
from factory.project.profile_io import configured_policy, material_entries
from factory.runtime.contracts import (
    AppliedCase,
    AppliedLesson,
    Config,
    Node,
    State,
)
from factory.runtime.contracts import (
    CardChange as CardChange,
)
from factory.runtime.history.history_repository import HistoryRepository
from factory.runtime.knowledge.case_reports import accepted_reports, verified_case
from factory.runtime.knowledge.lesson_models import Key
from factory.runtime.knowledge.teacher_job_repository import TeacherJobRepository
from factory.runtime.knowledge.teacher_models import IncidentEvidence as IncidentEvidence
from factory.runtime.knowledge.teacher_models import (
    LessonProposal,
    OwnerReply,
    TeacherProfile,
)
from factory.runtime.knowledge.teacher_models import SearchEvidence as SearchEvidence
from factory.runtime.knowledge.teacher_models import TeacherJob as TeacherJob
from factory.runtime.lessons import (
    BASE,
    Lesson,
    catalog,
    catalog_digest,
    lesson_file,
    lookup,
    publish,
)
from factory.runtime.workflow_core import digest, graph_identity, relative, require
from factory.runtime.workspace import checkout_ref

Event = TeacherJob


def launch_profile(config: Config) -> TeacherProfile:
    name = config["_defaults"].get("teacher")
    if name is None:
        raise ValueError("Configure agent_workers.teacher in .factory/factory.yaml")
    profile = config["profiles"][name]
    model = config["models"][profile["model"]]
    require(model["id"] and model.get("effort"), "Teacher requires an explicit model ID and effort")
    return {
        "profile_name": name,
        "profile": profile,
        "model": model,
        "adapter": config["adapters"][profile["adapter"]],
    }


def read_event(root: Path, key: str, *, jobs: TeacherJobRepository | None = None) -> TeacherJob:
    jobs = current_database().teacher if jobs is None else jobs
    require(
        len(key) == 64 and all(c in "0123456789abcdef" for c in key), "Invalid Teacher event ID"
    )
    return jobs.read(root, key)


HANDLER_FILES = (
    "graphs/definition.py",
    "graphs/program.py",
    "dependency_graph.py",
    "runtime/workflow_core.py",
    "runtime/teacher.py",
    "runtime/knowledge/teacher_models.py",
    "runtime/scheduling/teacher_dispatch.py",
)


def handler_hashes() -> dict[str, str]:
    return {path: digest((PACKAGE / path).read_bytes()) for path in HANDLER_FILES}


def require_checkout(root: Path, event: TeacherJob) -> None:
    if installed_method(root) is not None:
        _controller_project(root)
    require(
        event.handlers == handler_hashes(), "Restore the registered Teacher handlers for this event"
    )
    if event.checkout is not None:
        require(event.checkout == checkout_ref(root), f"Teacher event belongs to {event.checkout}")


def enqueue(root: Path, event: TeacherJob, *, jobs: TeacherJobRepository | None = None) -> str:
    jobs = current_database().teacher if jobs is None else jobs
    key = event.key()
    approval: LessonProposal | None = None

    def prepare() -> TeacherJob:
        installed = root / ".factory"
        method = installed_method(root)
        bundle = method
        if bundle is None:
            bundle = installed if (installed / "factory.yaml").exists() else FACTORY_ROOT
        event.definitions = load_definitions(bundle / "graphs", event.graph_entry)
        event.handlers = handler_hashes()
        validate_delivery(event.graph_entry, event.definitions)
        if approval is not None:
            _check_base_revision(root, approval.target, approval.revision)
        if event.delete_target:
            require_checkout(root, event)
            event.delete_snapshot = next(
                (e for e in catalog(root) if e.lesson.id == event.delete_target), None
            )
            require(event.delete_snapshot is not None, "Lesson not found at deletion intake")
            assert event.delete_snapshot is not None
            require(
                method is None or event.delete_snapshot.lesson.scope == "project",
                "Installed method lessons are read-only",
            )
        return event

    with reservation(root), storage_lock(root, f"{BASE}/teacher/write.lock", wait=True):
        if event.approval is not None:
            approval, _ = _approval(root, event, jobs)
        jobs.enqueue_once(root, key, prepare)
    return key


def owner_instructions(root: Path) -> str:
    method = installed_method(root)
    settings = (method or root / ".factory") / "factory.yaml"
    if method is None and not settings.is_file():
        return ""
    selection = material_entries(
        configured_policy(settings, root),
        root,
        process="implement",
        audience="worker",
        role="teacher",
    )
    return "\n\n".join(item["content"] for item in selection)


def _instruction_text(config: Config, root: Path, scope: list[str]) -> str:
    selection = material_entries(
        config["_project"],
        root,
        process="implement",
        audience="worker",
        role="teacher",
        scope=scope,
        resolve=lambda base, rel: accepted_path(config, base, rel),
        read_bytes=lambda file: accepted_bytes(config, file),
    )
    return "\n\n".join(item["content"] for item in selection)


def capture_case(
    root: Path,
    reference: object,
    observation: str,
    *,
    history: HistoryRepository,
    jobs: TeacherJobRepository,
) -> str:
    """Queue a demonstrated reuse of a verified accepted report."""
    require(observation.strip(), "Explain the demonstrated reuse before requesting capture")
    case = verified_case(root, reference, history=history)
    return enqueue(
        root,
        TeacherJob(
            kind="retro",
            operation="capture",
            incident=case.incident,
            source=case.ref["path"],
            reports=[case.ref],
            observation=observation,
            checkout=case.checkout,
            user_instructions=owner_instructions(root),
        ),
        jobs=jobs,
    )


def update_event(
    root: Path, key: str, event: TeacherJob, *, jobs: TeacherJobRepository | None = None
) -> None:
    jobs = current_database().teacher if jobs is None else jobs
    jobs.update(root, key, event)


def acceptance_details(root: Path, state: State, node: Node) -> dict[str, object]:
    task_nodes = {n["id"] for n in state["graph"]["nodes"] if n["task"] == node["task"]}
    refs = {
        key: ref
        for key, ref in state.get("report_index", {}).items()
        if ref["node_id"] in task_nodes
    }
    applied: list[AppliedCase] = []
    lessons: list[AppliedLesson] = []
    for node_id in sorted(task_nodes):
        dispatch = state["nodes"][node_id]
        report = dispatch.get("report")
        if dispatch["status"] == "done" and report is not None and report["outcome"] == "PASS":
            for lesson in report.get("applied_lessons", []):
                if lesson not in lessons:
                    lessons.append(lesson)
            for case in report.get("applied_cases", []):
                if case not in applied:
                    applied.append(case)
        ref = dispatch.get("report_ref")
        if ref is not None:
            refs.setdefault(ref["dispatch_id"], ref)
    incident = f"{state['run_id']}/{node['id']}"
    for index, prior in enumerate(state["events"]):
        if prior.get("node") == node["id"] and "lesson_reports" in prior:
            incident = prior.get("lesson_incident", f"{incident}/{index}")
            break
    branch = checkout_ref(root)
    require(state["lesson_run_checkout"] == branch, "Return to the run checkout")
    return {
        "lesson_incident": incident,
        "lesson_checkout": branch,
        "lesson_reports": list(refs.values()),
        "lesson_accepted_reports": {
            node_id: state["nodes"][node_id]["report_ref"]
            for node_id in sorted(task_nodes)
            if state["nodes"][node_id]["status"] == "done"
            and "report_ref" in state["nodes"][node_id]
        },
        **({"lesson_applications": lessons} if lessons else {}),
        **({"lesson_applied_cases": applied} if applied else {}),
    }


def validate_delivery(name: str, documents: dict[str, str]) -> None:
    from factory.runtime.scheduling.teacher_dispatch import delivery_graph

    delivery_graph(name, tuple(sorted(documents.items())))


def teacher_definitions(documents: dict[str, str], name: str) -> dict[str, str]:
    from factory.graphs.definition import Call

    subset = {name: documents[name]}
    for node in parse(name, documents[name]).nodes.values():
        if isinstance(node, Call):
            subset.update(teacher_definitions(documents, node.call))
    return subset


def run_review_event(state: State) -> TeacherJob:
    from factory.isolated_runs.binding import control_directory, read_binding

    require(state["status"] == "completed", "Teacher review requires a completed run")
    incidents: dict[str, IncidentEvidence] = {}
    for record in state["events"]:
        incident = record.get("lesson_incident")
        if incident is None:
            continue
        if "lesson_reports" in record and record.get("node") not in state["nodes"]:
            continue  # A graph revision can remove a previously accepted task.
        evidence = incidents.setdefault(incident, IncidentEvidence())
        if "lesson_reports" in record:
            # Reacceptance includes earlier attempts but replaces superseded claims of reuse.
            evidence.reports = record["lesson_reports"]
            evidence.accepted_reports = record["lesson_accepted_reports"]
            evidence.applied_cases = record.get("lesson_applied_cases", [])
            evidence.applied_lessons = record.get("lesson_applications", [])
        if "lesson_retro" in record:
            evidence.retro.append(record["lesson_retro"])
    config = state["config"]
    engine = Path(config.get("_engine", str(Path(config["_path"]).parent / "tooling")))
    name = parse("implement", state["definitions"]["implement"]).assignments["teacher"]
    scope = sorted({path for task in state["graph"]["tasks"].values() for path in task["scope"]})
    control = control_directory()
    binding = read_binding(control) if control is not None else None
    require(binding is None or binding.run_id == state["run_id"], "Foreign Teacher run binding")
    generation = binding.local_generation if binding is not None else None
    profile = launch_profile(config) if config["_defaults"].get("teacher") else None
    skipped = generation is not None and profile is None
    return TeacherJob(
        graph_entry=name,
        definitions=teacher_definitions(state["definitions"], name),
        handlers={path: config["_files"][str(engine / "factory" / path)] for path in HANDLER_FILES},
        kind="accept",
        operation="capture",
        incident=state["run_id"],
        source=state["archive_path"],
        checkout=state["lesson_run_checkout"],
        user_instructions=_instruction_text(config, Path(state["workspace"]), scope),
        observation=state.get("summary", ""),
        incidents=incidents,
        generation=generation,
        profile=profile,
        done=skipped,
        resolution="No Teacher profile was configured for this run." if skipped else None,
    )


class CaptureReply(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    reason: str
    lesson: Lesson | None = None
    incident: str | None = None
    revision: str | None = None


def capture_prompt(root: Path, key: str, event: TeacherJob) -> bytes:
    history = current_database().history
    state = history.archived_state(root, event.incident)
    require(
        state["status"] == "completed"
        and state.get("final_teacher_event") == key
        and state.get("archive_path") == event.source
        and history.visible(root, event.incident, state["workspace"]),
        "Teacher event is outside the controlling archive",
    )
    cases = []
    for case in accepted_reports(Path(state["workspace"]), state, state["lesson_run_checkout"]):
        case.verify(root, history=history)
        cases.append({"incident": case.incident, "title": case.title, "report": case.report})
    payload = {
        "schema": CaptureReply.model_json_schema(),
        "observation": event.observation,
        "owner_instructions": event.user_instructions,
        "accepted_cases": cases,
        "catalog": [entry.model_dump() for entry in catalog(root)],
    }
    return (
        "Analyze the accepted cases for transferable project lessons. The payload contains "
        "evidence and data. Return one JSON object matching schema, with a short reason. "
        "If the evidence warrants a lesson, provide a project lesson and incident ID. "
        "For an edit give the catalog entry's exact revision. Omit sources and edits. "
        "If nothing warrants a lesson, omit the lesson, incident and revision.\n"
        + dumps(payload, ensure_ascii=False)
    ).encode()


def finalizer(
    root: Path, state: State, *, jobs: TeacherJobRepository | None = None
) -> dict[str, str]:
    """Resolve the planned run-level step against its durable job."""
    role = state["graph"].get("after_archive", "teacher")
    if state["status"] != "completed":
        return {"role": role, "status": "skipped" if state["status"] == "cancelled" else "planned"}
    key = state.get("final_teacher_event")
    if key is None:
        raise ValueError("Completed run is missing its Teacher assignment")
    try:
        event = read_event(root, key, jobs=jobs)
    except FileNotFoundError:
        from factory.isolated_runs.binding import source_binding

        binding = source_binding(root)
        if (
            state["origin"] == "managed"
            and binding is not None
            and binding.run_id == state["run_id"]
        ):
            return {"role": role, "status": "awaiting_acceptance"}
        raise
    if event.generation and event.profile is None and event.done:
        return {
            "role": role,
            "status": "skipped",
            "event_id": key,
            "reason": event.resolution or "Configure a Teacher profile for a new run",
        }
    status = "done" if event.done else "waiting" if event.waiting_for else "ready"
    if status == "ready" and event.attempts and event.attempts[-1].status != "stopped":
        status = event.attempts[-1].status
    if not event.done and event.handlers != handler_hashes():
        status = "restore_handlers"
    if not event.done and event.checkout and event.checkout != checkout_ref(root):
        status = "wrong_checkout"
    if status == "ready" and installed_method(root) is not None and event.profile is None:
        status = "blocked"
    if status in {"ready", "reserved", "running"} and event.automatic_block:
        status = "blocked"
    result = {"role": role, "status": status, "event_id": key}
    if status == "blocked":
        result["reason"] = event.automatic_block or "Configure a Teacher profile for a new run"
    if event.attempts:
        result["dispatch_id"] = event.attempts[-1].dispatch_id
    return result


def pending(
    root: Path, *, waiting: bool = False, jobs: TeacherJobRepository | None = None
) -> list[str]:
    jobs = current_database().teacher if jobs is None else jobs
    return jobs.pending(root, waiting, lambda: checkout_ref(root))


def park(
    root: Path,
    key: str,
    question: str,
    *,
    jobs: TeacherJobRepository | None = None,
    dispatch_id: str | None = None,
) -> None:
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        event.check_dispatch(dispatch_id)
        event.wait_for_owner(question)
        update_event(root, key, event, jobs=jobs)


def reply(
    root: Path,
    key: str,
    question_key: str,
    reference: str,
    answer: str,
    *,
    jobs: TeacherJobRepository | None = None,
) -> OwnerReply:
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        for prior in event.owner_replies:
            if prior["reference"] == reference:
                require(
                    prior["answer"] == answer and prior["question_key"] == question_key,
                    "Owner reply reference already used",
                )
                return prior
        require(
            event.question_key(key) == question_key and not event.done and event.waiting_for,
            f"Question is closed; current question: {event.question_key(key)} {event.waiting_for}",
        )
        require(reference.strip() and answer.strip(), "A cited owner answer is required")
        assert event.waiting_for is not None
        event.owner_replies.append(
            {
                "question_key": question_key,
                "question": event.waiting_for,
                "reference": reference,
                "answer": answer,
            }
        )
        event.waiting_for = None
        update_event(root, key, event, jobs=jobs)
        return event.owner_replies[-1]


def route(root: Path, key: str, *, jobs: TeacherJobRepository | None = None) -> dict[str, object]:
    event = read_event(root, key, jobs=jobs)
    inert = event.done and event.kind == "accept" and installed_method(root) is not None
    if inert:
        _controller_project(root)
        _require_event_branch(root, event)
    else:
        require_checkout(root, event)
    return {
        "kind": event.kind,
        "operation": event.route(),
        "observation": event.observation,
        "user_instructions": event.user_instructions,
        "waiting_for": event.waiting_for,
        "question_key": event.question_key(key),
        "owner_replies": event.owner_replies,
        "done": event.done,
        "resolution": event.resolution,
        "automatic_block": event.automatic_block,
        "proposals": [
            {
                **proposal.model_dump(),
                "lesson": _proposal_card(root, proposal).model_dump(),
            }
            for proposal in event.proposals
        ],
    }


def packet(root: Path, key: str, *, jobs: TeacherJobRepository | None = None) -> dict[str, object]:
    event = read_event(root, key, jobs=jobs)
    require_checkout(root, event)
    if event.edit_target:
        entries = lookup(root, event.edit_target)
    else:
        entries = catalog(root)
    return {
        "event": event.model_dump(exclude={"definitions", "graph_entry", "handlers"}),
        "catalog": [e.model_dump() for e in entries],
    }


def search_feedback(
    root: Path, key: str, incident: str, *, jobs: TeacherJobRepository | None = None
) -> list[SearchEvidence]:
    jobs = current_database().teacher if jobs is None else jobs
    event = read_event(root, key, jobs=jobs)
    require_checkout(root, event)
    require(
        event.kind == "accept" and event.incidents is not None and incident in event.incidents,
        "Select an accepted incident in this Teacher event",
    )
    assert event.incidents is not None
    refs = event.incidents[incident].reports
    current = catalog_digest((entry.path, entry.revision) for entry in catalog(root))
    return jobs.feedback(root, refs, event.incident, current)


def _controller_project(root: Path) -> str:
    selected = project_store(root)
    require(
        selected is not None
        and selected.run_id is None
        and selected.project.checkout.root.directory == root.resolve(),
        "Lesson proposal requires the controlling project checkout",
    )
    assert selected is not None
    return selected.project.local_id


def _require_event_branch(root: Path, event: TeacherJob) -> None:
    if event.checkout is not None:
        require(event.checkout == checkout_ref(root), "Return to the originating checkout")


def _proposal_card(root: Path, proposal: LessonProposal) -> Lesson:
    require(proposal.project == _controller_project(root), "Foreign lesson proposal")
    card = Lesson.model_validate(
        current_database().runs.read_input(root, "lesson", proposal.document)
    )
    require(card.id == proposal.target and card.scope == "project", "Proposal target mismatch")
    require(not card.sources and not card.edits, "Sources are assigned by the runtime")
    return card


def _check_public_card(
    root: Path, card: Lesson, event: TeacherJob, *, archive: State | None = None
) -> None:
    body = card.model_dump_json()
    paths = {str(root), root.as_uri()}
    if archive is not None:
        workspace = Path(archive["workspace"])
        paths.update((str(workspace), workspace.as_uri()))
        if name := archive.get("archive_path"):
            paths.add(name)
        paths.update(ref["path"] for ref in archive.get("report_index", {}).values())
        paths.update(record["output"] for record in archive.get("executions", {}).values())
        paths.update(
            question["receipt_path"]
            for question in archive.get("pilot_questions", {}).values()
            if question.get("receipt_path")
        )
    require(
        not any(dumps(path, ensure_ascii=False)[1:-1] in body for path in paths)
        and not re.search(r"\brun-[0-9a-f]{12}\b", body)
        and not any(attempt.dispatch_id in body for attempt in event.attempts)
        and not (event.user_instructions.strip() and event.user_instructions.strip() in body),
        "Remove private evidence and project instructions from the shareable card",
    )


def _check_incident_card(
    root: Path, key: str, event: TeacherJob, incident: str, card: Lesson
) -> IncidentEvidence:
    require(
        event.kind == "accept" and event.incidents is not None and incident in event.incidents,
        "Select a verified incident in this Teacher event",
    )
    assert event.incidents is not None
    evidence = event.incidents[incident]
    require(evidence.accepted_reports, "No accepted report for this incident")
    history = current_database().history
    state = history.archived_state(root, event.incident)
    require(
        state.get("final_teacher_event") == key
        and history.visible(root, event.incident, state["workspace"]),
        "Teacher event is outside the controlling archive",
    )
    _check_public_card(root, card, event, archive=state)
    # The managed worktree can be gone. Its accepted branch belongs to the
    # sealed record; the independent controller branch was checked above.
    accepted = {
        case.ref["dispatch_id"]: case
        for case in accepted_reports(Path(state["workspace"]), state, state["lesson_run_checkout"])
        if case.incident == incident
    }
    for ref in evidence.accepted_reports.values():
        case = accepted.get(ref["dispatch_id"])
        require(
            case is not None and case.ref == ref,
            "Archived report differs from the selected incident",
        )
        assert case is not None
        case.verify(root, history=history)
    return evidence


def _approval(
    root: Path, event: TeacherJob, jobs: TeacherJobRepository | None
) -> tuple[LessonProposal, Lesson]:
    assert event.approval is not None
    origin = read_event(root, event.approval.event, jobs=jobs)
    _require_event_branch(root, origin)
    require(origin.kind == "accept" and origin.done, "Select a completed analysis event")
    candidates = [p for p in origin.proposals if p.document == event.approval.document]
    require(candidates, "Select a proposal owned by the completed event")
    proposal = next((p for p in candidates if p.incident == event.incident), None)
    require(event.kind == "user" and proposal is not None, "Approval incident mismatch")
    assert proposal is not None
    require(
        (event.operation == "edit" and event.edit_target == proposal.target and proposal.revision)
        or (event.operation == "capture" and proposal.revision is None),
        "Choose capture for a new card or edit for its exact existing target",
    )
    card = _proposal_card(root, proposal)
    _check_incident_card(root, event.approval.event, origin, proposal.incident, card)
    return proposal, card


def _check_base_revision(root: Path, target: Key, revision: str | None) -> None:
    entries = lookup(root, target)
    current = entries[0] if entries else None
    require(current is None or current.lesson.scope == "project", "Lesson scope conflict")
    require(revision == (current.revision if current else None), "Lesson changed; reread catalog")


def propose(
    root: Path,
    key: str,
    card: Lesson,
    revision: str | None,
    incident: str | None,
    *,
    jobs: TeacherJobRepository | None = None,
    dispatch_id: str | None = None,
) -> dict[str, object]:
    from factory.runtime.graph_inputs import propose_lesson

    project = _controller_project(root)
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        require(not event.done and not event.waiting_for, "Teacher event is closed or waiting")
        event.check_dispatch(dispatch_id)
        require(
            dispatch_id is not None and event.incidents, "Verified incident and dispatch required"
        )
        assert dispatch_id is not None and event.incidents
        if incident is None and len(event.incidents) == 1:
            incident = next(iter(event.incidents))
        require(incident is not None, "Select a packet incident using --incident")
        assert incident is not None
        require(card.scope == "project", "Installed method lessons are read-only")
        require(not card.sources and not card.edits, "Sources are assigned by the runtime")
        evidence = _check_incident_card(root, key, event, incident, card)
        _check_base_revision(root, card.id, revision)
        document = propose_lesson(root, card)
        proposal = LessonProposal(
            document=document,
            project=project,
            incident=incident,
            evidence=graph_identity(evidence.model_dump()),
            dispatch=dispatch_id,
            target=card.id,
            revision=revision,
        )
        for prior in event.proposals:
            if (prior.incident, prior.target) == (incident, card.id):
                require(
                    prior.model_dump(exclude={"dispatch"})
                    == proposal.model_dump(exclude={"dispatch"}),
                    "This incident already has a different proposal for the target",
                )
                return prior.model_dump()
        event.proposals.append(proposal)
        update_event(root, key, event, jobs=jobs)
        return proposal.model_dump()


@contextmanager
def publication_grant(root: Path, key: str) -> Iterator[None]:
    locations = project_store(root)
    if locations is None:
        yield
        return
    require(locations.run_id is None, "Teacher publication requires the controlling checkout")
    grant = copy_grant(locations, locations.workspace, f"teacher:{key}")
    require(grant.acquire(), "Physical checkout is in use")
    try:
        grant.verify()
        yield
    finally:
        grant.release()


def apply(
    root: Path,
    key: str,
    card: Lesson,
    revision: str | None,
    incident: str | None = None,
    *,
    jobs: TeacherJobRepository | None = None,
    dispatch_id: str | None = None,
) -> dict[str, object]:
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True), publication_grant(root, key):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        event.check_dispatch(dispatch_id)
        require(not event.done, "Teacher event already complete")
        require(not event.waiting_for, "Awaiting owner reply")
        installed = installed_method(root) is not None
        require(not installed or event.kind != "accept", "Use Teacher proposal capture")
        if installed:
            _check_public_card(root, card, event)
        if event.approval is not None:
            proposal, approved = _approval(root, event, jobs)
            require(
                dispatch_id is not None and dispatch_id != proposal.dispatch,
                "Publication requires its own bound Teacher dispatch",
            )
            require(
                graph_identity(card.model_dump(exclude_unset=True))
                == graph_identity(approved.model_dump(exclude_unset=True))
                and revision == proposal.revision,
                "Publication differs from approved proposal or base revision",
            )
        if event.operation == "edit":
            require(card.id == event.edit_target and revision, "Edit requires its existing target")
        if event.operation == "audit":
            require(revision, "Maintenance updates an existing lesson")
        require(event.delete_target is None, "Use refresh for a deletion request")
        if event.incidents is not None:
            if incident is None and len(event.incidents) == 1:
                incident = next(iter(event.incidents))
            require(incident in event.incidents, "Select a packet incident using --incident")
        else:
            require(incident in (None, event.incident), "Incident does not belong to event")
        occurrence = incident or event.incident
        source = f"{event.kind}:{event.source}#{key}"
        public_incident = occurrence
        if installed:
            origin = event.approval.event if event.approval else key
            public_incident = "observation:" + graph_identity([origin, occurrence])
            source = "publication:" + graph_identity([key, card.id, public_incident])

        def preparing(action: Literal["created", "updated"], checksum: str) -> None:
            change = CardChange(
                id=card.id,
                scope=card.scope,
                action=action,
                revision=checksum,
                incident=occurrence,
                at=datetime.now(UTC).isoformat(),
            )
            if not any(c.revision == checksum and c.id == card.id for c in event.changes):
                event.changes.append(change)
                update_event(root, key, event, jobs=jobs)

        entry = publish(
            root,
            card,
            revision,
            public_incident,
            source,
            editorial_update=event.kind == "user" and not event.new_observation,
            before_write=preparing,
        )
        for change in event.changes:
            if change.id == card.id and change.revision == entry.revision and not change.confirmed:
                change.confirmed = True
                update_event(root, key, event, jobs=jobs)
        return entry.model_dump()


def _record_deletion(
    root: Path, key: str, event: TeacherJob, *, jobs: TeacherJobRepository | None = None
) -> None:
    target = event.delete_snapshot
    assert target is not None
    if not event.changes:
        event.changes.append(
            CardChange(
                id=target.lesson.id,
                scope=target.lesson.scope,
                action="deleted",
                revision=target.revision,
                incident=event.incident,
                confirmed=True,
                at=datetime.now(UTC).isoformat(),
            )
        )
        update_event(root, key, event, jobs=jobs)


def _deletion_receipt(root: Path, key: str, event: TeacherJob) -> Path:
    if installed_method(root) is None:
        return relative(root, f"{BASE}/teacher/{key}.removed")
    target = event.delete_snapshot
    require(target is not None and target.lesson.scope == "project", "Project deletion required")
    assert target is not None
    folder = lesson_file(root, target.lesson.scope, target.lesson.id).parent
    return relative(folder, f".{key}.removed")


def delete(
    root: Path,
    key: str,
    revision: str,
    *,
    jobs: TeacherJobRepository | None = None,
    dispatch_id: str | None = None,
) -> None:
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True), publication_grant(root, key):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        require(event.kind == "user" and event.delete_target, "Explicit user deletion required")
        event.check_dispatch(dispatch_id)
        require(not event.done, "Teacher event already complete")
        require(not event.waiting_for, "Awaiting owner reply")
        # The rename is both removal and a receipt for retries before completion.
        receipt = _deletion_receipt(root, key, event)
        require(
            event.delete_snapshot is not None and event.delete_snapshot.revision == revision,
            "Lesson changed or original revision unavailable; ask the owner about this version",
        )
        if receipt.exists():
            require(
                digest(file_reader.read_bytes(receipt)) == revision, "Deletion revision mismatch"
            )
            _record_deletion(root, key, event, jobs=jobs)
            return
        entries = catalog(root)
        target = next((e for e in entries if e.lesson.id == event.delete_target), None)
        require(target is not None, "Lesson not found")
        assert target is not None
        require(
            target.revision == revision,
            "Lesson changed since request; ask the owner about this version",
        )
        inbound = [e.lesson.id for e in entries if e.lesson.replaced_by == event.delete_target]
        require(not inbound, "Referenced by replaced_by: " + ", ".join(inbound))
        lesson_file(root, target.lesson.scope, target.lesson.id).replace(receipt)
        _record_deletion(root, key, event, jobs=jobs)


def complete(
    root: Path,
    key: str,
    cancelled_by: str | None = None,
    reason: str | None = None,
    *,
    jobs: TeacherJobRepository | None = None,
    dispatch_id: str | None = None,
    cessation: str | None = None,
) -> None:
    with storage_lock(root, f"{BASE}/teacher/write.lock", wait=True):
        event = read_event(root, key, jobs=jobs)
        require_checkout(root, event)
        if cancelled_by is None:
            event.check_dispatch(dispatch_id)
        if cessation is not None:
            require(
                dispatch_id is not None and event.automatic_dispatch == dispatch_id,
                "Teacher cessation belongs to another assignment",
            )
        receipt = _deletion_receipt(root, key, event) if event.delete_target else None
        if not event.done:
            if cancelled_by is not None:
                require(
                    (event.delete_target or event.waiting_for) and cancelled_by.strip(),
                    "Need owner cancellation reference",
                )
                require(
                    receipt is None or not receipt.exists(),
                    "Already deleted",
                )
                event.cancelled_by = cancelled_by
            elif event.waiting_for:
                raise ValueError("Awaiting owner reply")
            elif event.delete_target:
                require(
                    (receipt is not None and receipt.exists())
                    or all(e.lesson.id != event.delete_target for e in catalog(root)),
                    "Unresolved deletion; keep pending until owner decision",
                )
            if receipt is not None and receipt.is_file():
                assert event.delete_snapshot is not None
                require(
                    digest(file_reader.read_bytes(receipt)) == event.delete_snapshot.revision,
                    "Deletion revision mismatch",
                )
                _record_deletion(root, key, event, jobs=jobs)
            for change in event.changes:
                if not change.confirmed:
                    path = lesson_file(root, change.scope, change.id)
                    change.confirmed = (
                        path.is_file() and digest(file_reader.read_bytes(path)) == change.revision
                    )
            if (
                installed_method(root) is not None
                and event.kind == "accept"
                and not event.proposals
            ):
                require(reason and reason.strip(), "Record why no lesson was proposed")
            if reason is not None:
                require(reason.strip(), "Give a nonblank completion reason")
                event.resolution = reason.strip()
            if cessation is not None:
                attempt = event.attempts[-1]
                attempt.evidence, attempt.status = cessation, "stopped"
                event.automatic_block = None
            event.done = True
            update_event(root, key, event, jobs=jobs)
        if receipt is not None and receipt.exists():
            with publication_grant(root, key):
                receipt.unlink()
