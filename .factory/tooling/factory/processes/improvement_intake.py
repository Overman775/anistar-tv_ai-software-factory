"""Freeze a manual review's authority, sources and profile before issuing any assignment."""

import argparse
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory.context import context
from factory.database.port import DatabaseBackend
from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_lock
from factory.processes import engine, improvement_evidence, retro_sources
from factory.processes.configuration import load_process_config
from factory.processes.improvement_evidence import SourceRead
from factory.processes.records import ProcessRun
from factory.processes.retro_sources import SourceMaterial
from factory.runtime.retro.models import RetroReport
from factory.runtime.retro.overview import Overview, OwnerQuestion, select, weekly_summary
from factory.runtime.scheduling.orchestrator_graph import stop_identity
from factory.runtime.workflow_config import improvement_profile, instruction_pin
from factory.runtime.workflow_core import graph_identity, relative, require

ERRORS = (OSError, ValueError, LookupError)


def current_questions(
    root: Path, source: Path, project: str, variant: str, db: DatabaseBackend
) -> Overview:
    result = Overview()
    if source.is_dir():
        _current_stops(source, project, db, result)
    else:
        result.gaps["source-workspace"] = f"Source workspace unavailable: {source}"
    for workspace in dict.fromkeys((source, root)):
        if not workspace.is_dir():
            continue
        try:
            result.questions.extend(_teacher_questions(workspace, source, project, variant, db))
        except ERRORS as exc:
            result.gaps[f"teacher-stops:{workspace}"] = str(exc)
    return result


def _current_stops(source: Path, project: str, db: DatabaseBackend, result: Overview) -> None:
    try:
        if db.runs.has_current(source):
            state = db.runs.get_current(source)
            if state["config"]["_project"]["data"]["id"] == project and state["status"] == "active":
                run_id = state["run_id"]
                for task, stop in state.get("escalation_stops", {}).items():
                    result.questions.append(
                        OwnerQuestion(
                            run_id=run_id, key=stop_identity(state, task), question=stop["reason"]
                        )
                    )
                for node in state["nodes"].values():
                    report = node.get("report")
                    if node["status"] == "blocked" and report and "approval_request" in report:
                        req = report["approval_request"]
                        if key := req.get("id"):
                            result.questions.append(
                                OwnerQuestion(run_id=run_id, key=key, question=req["action"])
                            )
    except ERRORS as exc:
        result.gaps["current-stops"] = str(exc)


def _teacher_questions(
    workspace: Path, source: Path, project: str, variant: str, db: DatabaseBackend
) -> list[OwnerQuestion]:
    from factory.runtime.workspace import checkout_ref

    questions = []
    for key in db.teacher.pending(workspace, True, lambda: checkout_ref(workspace)):
        job = db.teacher.read(workspace, key)
        origin = job.review_origin
        if origin is not None:
            if (origin.source, origin.project, origin.variant) != (str(source), project, variant):
                continue
        elif workspace != source:
            continue
        question_key = job.question_key(key)
        if job.waiting_for and question_key:
            questions.append(
                OwnerQuestion(
                    run_id=origin.run_id if origin else job.incident,
                    key=question_key,
                    question=job.waiting_for,
                    teacher_event=key,
                )
            )
    return questions


def census(root: Path, source: Path, project: str, variant: str, db: DatabaseBackend) -> Overview:
    current = current_questions(root, source, project, variant, db)
    if "source-workspace" in current.gaps:
        return current
    try:
        ledger = db.history.census(source, project)
        current.events.extend(ledger.events)
        current.questions.extend(ledger.questions)
        current.gaps.update(ledger.gaps)
    except ERRORS as exc:
        current.gaps["workflow-list"] = str(exc)
    return current


def reminders(root: Path, run: ProcessRun) -> Overview:
    from factory.processes import improvement_selection

    subject = run.subject
    db = current_database()
    source = Path(subject["intake"]["source"])
    result = current_questions(root, source, subject["project"], subject["variant"], db)
    if "source-workspace" not in result.gaps:
        try:
            rows = db.processes.review_evidence(
                source,
                improvement_evidence.scope_key(source, subject["project"], subject["variant"]),
            )
            improvement_evidence.merge(rows, result)
        except ERRORS as exc:
            result.gaps["supplemental-evidence"] = str(exc)
    try:
        for item in improvement_selection.questions(root, subject["variant"], source=source):
            result.questions.append(OwnerQuestion.model_validate(item))
    except ERRORS as exc:
        result.gaps["lesson-questions"] = str(exc)
    return result


def _source_reader(
    root: Path, source: Path, project: str, intake: dict[str, Any], db: DatabaseBackend
) -> tuple[Overview, Callable[[str, list[str] | None], SourceRead]]:
    general = intake["scope"] == "general"
    overview = census(root, source, project, intake["variant"], db) if general else Overview()
    supplemental = {}
    available = source.is_dir()
    if not available:
        overview.gaps["source-workspace"] = f"Source workspace unavailable: {source}"
    if available and (general or intake["run"]):
        try:
            rows = db.processes.review_evidence(
                source, improvement_evidence.scope_key(source, project, intake["variant"])
            )
            if not general:
                rows = [row for row in rows if row["data"]["run_id"] == intake["run"]]
            supplemental = improvement_evidence.merge(rows, overview)
        except ERRORS as exc:
            overview.gaps["supplemental-evidence"] = str(exc)

    def read_source(run_id: str, pending: list[str] | None) -> SourceRead:
        result = SourceRead()
        if not available:
            result.unavailable[run_id] = overview.gaps["source-workspace"]
            return result
        extras = supplemental.get(run_id, [])
        if pending is not None:
            wanted = set(pending)
            extras = [item for item in extras if item["event_ref"] in wanted]
        native_refs = [ref for ref in pending or () if not ref.startswith("evidence:")]
        if native_refs or pending is None:
            try:
                result.material = retro_sources.workflow_material(source, run_id, db)
            except ERRORS as exc:
                for ref in native_refs or ([run_id] if not extras else []):
                    result.unavailable[ref] = str(exc)
        return improvement_evidence.supplement(source, run_id, extras, result)

    return overview, read_source


def _registry_scope(
    root: Path, intake: dict[str, Any], overview: Overview
) -> tuple[list[str], dict[tuple[str, str], dict[str, Any]]]:
    from factory.processes import improvement_selection

    general = intake["scope"] == "general"
    ids = []
    if general and not intake["analysis_only"]:
        try:
            ids = improvement_selection.ready(
                root, intake["variant"], source=Path(intake["source"])
            )
        except ERRORS as exc:
            overview.gaps["finding-list"] = str(exc)
    if intake["finding"]:
        ids = improvement_selection.eligible(
            root, intake["variant"], [intake["finding"]], reconsider=True
        )
    questions = {(q.run_id, q.key): q.model_dump() for q in overview.questions}
    if general:
        try:
            for question in improvement_selection.questions(
                root, intake["variant"], source=Path(intake["source"])
            ):
                questions[question["run_id"], question["key"]] = question
        except ERRORS as exc:
            overview.gaps["lesson-questions"] = str(exc)
    return ids, questions


def _sources(
    root: Path, intake: dict[str, Any], project: str, history: list[dict[str, Any]]
) -> dict[str, Any]:
    db = current_database()
    source = Path(intake["source"])
    general = intake["scope"] == "general"
    materials: list[SourceMaterial] = []
    gaps: dict[str, str] = {}
    previous_gaps: dict[str, dict[str, str]] = {}
    for checkpoint in history:
        previous_gaps = checkpoint["gaps"]
    overview, read_source = _source_reader(root, source, project, intake, db)
    now = time.time()
    queue = select(overview, history, now)
    selected: list[str] = []
    refs: dict[str, list[str]] = {}
    collected: dict[str, SourceRead] = {}
    source_gaps: dict[str, dict[str, str]] = {}
    report = None
    source_authors = []
    run_ids = []
    if general:
        # Probe only archives that previously failed. Unchanged gaps do not occupy another slot.
        for run_id in previous_gaps.keys() & queue.pending.keys():
            result = read_source(run_id, queue.pending[run_id])
            collected[run_id] = result
            if result.unavailable:
                source_gaps[run_id] = result.unavailable
        run_ids = [
            e.run_id
            for e in queue.events
            if e.run_id not in collected or collected[e.run_id].material is not None
        ][:5]
    elif intake["report"]:
        prior = db.processes.get(root, intake["report"])
        require(
            prior.process == "meta-retro"
            and prior.state.terminal == "completed"
            and prior.subject["variant"] == intake["variant"]
            and prior.subject["intake"]["source"] == str(source),
            "Need an accepted report from this variant and source workspace",
        )
        report = prior.state.facts["report"]
        source_authors = [
            attempt.handle for attempt in prior.state.attempts.get("retro", []) if attempt.handle
        ]
        materials = [
            SourceMaterial.model_validate_json(json.dumps(m)) for m in prior.subject["sources"]
        ]
    elif intake["run"]:
        run_ids = [intake["run"]]
    elif intake["file"]:
        try:
            materials = [
                retro_sources.supplied_material(
                    source, intake["file"], intake["source_process"], registry=root
                )
            ]
        except ERRORS as exc:
            gaps[intake["file"]] = str(exc)
    for run_id in run_ids:
        pending = queue.pending.get(run_id) if general else None
        result = collected.get(run_id) or read_source(run_id, pending)
        if result.unavailable:
            source_gaps[run_id] = result.unavailable
        if result.material is not None:
            materials.append(result.material)
            selected.append(run_id)
            if pending is not None:
                refs[run_id] = [ref for ref in pending if ref not in result.unavailable]
    for run_id, known in previous_gaps.items():
        for ref, cause in known.items():
            channel = "supplemental-evidence" if ref.startswith("evidence:") else "workflow-list"
            if channel in overview.gaps or "source-workspace" in overview.gaps:
                source_gaps.setdefault(run_id, {})[ref] = cause
    gaps.update(
        {
            run_id: "; ".join(dict.fromkeys(missing.values()))
            for run_id, missing in source_gaps.items()
        }
    )
    ids, questions = _registry_scope(root, intake, overview)
    return {
        "sources": [m.model_dump(mode="json") for m in materials],
        "incoming_report": report,
        "source_authors": source_authors,
        "ready": ids,
        "queue_size": len(queue.events),
        "selected": selected,
        "sample": run_ids,
        "since": history[0]["since"] if history else now - 7 * 86400,
        "enumerated_sources": [
            channel
            for channel in ("workflow-list", "supplemental-evidence")
            if general and channel not in overview.gaps and "source-workspace" not in overview.gaps
        ],
        "references": {run: refs[run] for run in selected if run in refs},
        "weekly": {
            e.run_id: weekly_summary(overview.events, e)
            for e in queue.events
            if e.run_id in selected
        },
        "arrivals": queue.arrivals,
        "ignored": queue.ignored,
        "enumerated": general
        and not {"workflow-list", "source-workspace"}.intersection(overview.gaps),
        "source_gaps": source_gaps,
        "gaps": gaps | overview.gaps,
        "questions": list(questions.values()),
    }


def init(root: Path, args: argparse.Namespace) -> ProcessRun:
    require(args.request, "Provide a stable intake request")
    selected = load_process_config(root, args.config)
    config = Path(selected["_path"])
    project = selected["_project"]["data"]["id"]
    variant = args.variant or project
    source = (args.source_workspace or root).resolve()
    general = not any([args.source_run, args.source_file, args.report_run, args.finding])
    scope = improvement_evidence.scope_key(source, project, variant)
    submitted = None
    if args.report:
        require(
            args.source_run or args.source_file,
            "Import a report with its authorized source file or run",
        )
        submitted = RetroReport.model_validate_json(args.report.read_bytes()).model_dump(
            mode="json"
        )
    intake = {
        "scope": "general" if general else "targeted",
        "source": str(source),
        "config": str(config),
        "variant": variant,
        "task": args.task,
        "source_process": args.source_process,
        "file": args.source_file,
        "run": args.source_run,
        "report": args.report_run,
        "submitted_report_sha256": graph_identity(submitted) if submitted else None,
        "finding": args.finding,
        "analysis_only": args.analysis_only,
        "repository": str((args.repository or root).resolve()),
        "allowed_paths": args.allow_path,
        "target_branch": args.target_branch,
        "base": args.base,
        "allow_pr": args.allow_pr,
        "allow_capture": args.allow_capture,
    }
    for path in intake["allowed_paths"]:
        relative(Path(intake["repository"]), path)
    if intake["file"]:
        relative(source, intake["file"])
    db = current_database()
    run_id = engine.identifier("self-improvement", args.request)
    with storage_lock(root, ".factory/memory/process-locks/" + scope + ".lock", wait=True):
        if db.processes.exists(root, run_id):
            run = db.processes.get(root, run_id)
            require(run.subject["intake"] == intake, "Request ID already binds different authority")
            return run
        authority = graph_identity(intake)
        if existing := db.processes.review_request(root, args.request, authority):
            return db.processes.get(root, existing)
        history = db.processes.review_cycles(root, scope) if general else []
        if general and not args.analysis_only:
            for item in reversed(history):
                if item["busy"]:
                    attached = db.processes.review_request(
                        root, args.request, authority, active_run=item["run_id"]
                    )
                    assert attached is not None
                    return db.processes.get(root, attached)
        details = _sources(root, intake, project, history)
        if submitted:
            details["incoming_report"] = submitted
        profiles = {
            "retro": improvement_profile(selected, "retro"),
            "judge": improvement_profile(selected, "selection_judge"),
        }
        needed = set()
        if details["sources"] and not details["incoming_report"]:
            needed.add("retro")
        if not args.analysis_only and (details["sources"] or details["ready"]):
            needed.add("judge")
        assignment: dict[str, Any] = {"source": {"task": args.task}}
        if args.source_file:
            assignment["scope_files"] = [args.source_file]
        packets = {
            role: context.build(selected, root, profile, role, "self-improvement", assignment)
            for role, profile in profiles.items()
            if role in needed
        }
        from factory.processes.improvement_delivery import pin_repository

        subject = {
            "config_pin": instruction_pin(selected),
            "repository_pin": pin_repository(
                Path(intake["repository"]), intake["target_branch"], intake["base"]
            ),
            "child_profiles": {
                role: selected["_defaults"].get(role) for role in ("implementer", "judge")
            },
            **details,
            "intake": intake,
            "scope_key": scope if general and not args.analysis_only else None,
            "workspace": str(root),
            "project": project,
            "variant": variant,
            "profiles": profiles,
            "runners": {
                role: selected["profiles"][profile]["runner"] for role, profile in profiles.items()
            },
            "packets": packets,
            "mode": "analysis-only" if args.analysis_only else "record",
        }
        return engine.start(
            root, "self-improvement", args.request, subject, config.parent / "graphs"
        )
