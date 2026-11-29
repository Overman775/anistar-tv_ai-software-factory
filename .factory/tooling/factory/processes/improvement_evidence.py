"""Supplement native workflow history with owner-supplied, content-addressed evidence."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.database.port import DatabaseBackend
from factory.processes.retro_sources import SourceMaterial, supplied_material
from factory.runtime.retro.models import RetroSource
from factory.runtime.retro.overview import Overview, OwnerQuestion, SourceEvent, SuppliedEvent
from factory.runtime.workflow_core import graph_identity, require
from factory.runtime.workspace import checkout_ref


def scope_key(source: Path, project: str, variant: str) -> str:
    return graph_identity([str(source), project, variant, "general"])


def receive(
    db: DatabaseBackend, source: Path, scope: str, request: str, payload: dict[str, Any]
) -> str:
    event = SuppliedEvent.model_validate(payload)
    material = supplied_material(source, event.file, event.process)
    data = event.model_dump() | {"primary": material.source.evidence[0]}
    if event.kind == "owner-question":
        for key in db.teacher.pending(source, True, lambda: checkout_ref(source)):
            job = db.teacher.read(source, key)
            if job.incident == event.run_id and job.question_key(key) == event.key:
                data["teacher_event"] = key
                break
    return db.processes.add_review_evidence(source, scope, request, data)


def merge(rows: list[dict[str, Any]], overview: Overview) -> dict[str, list[dict[str, Any]]]:
    evidence: dict[str, list[dict[str, Any]]] = {}
    open_questions = {}
    for ordinal, row in enumerate(rows, 1):
        data = row["data"]
        run = data["run_id"]
        ref = "evidence:" + row["reference"]
        evidence.setdefault(run, []).append({**data, "event_ref": ref})
        overview.events.append(
            SourceEvent(
                run_id=run,
                kind=data["kind"],
                at=row["received"],
                sequence=row["native_before"],
                supplemental_order=ordinal,
                reference=ref,
            )
        )
        identity = run, data["key"]
        if data["kind"] == "owner-question" and not data.get("teacher_event"):
            open_questions[identity] = OwnerQuestion(
                run_id=run, key=data["key"], question=data["description"]
            )
        elif data["kind"] == "owner-answer":
            open_questions.pop(identity, None)
    overview.questions.extend(open_questions.values())
    return evidence


@dataclass
class SourceRead:
    material: SourceMaterial | None = None
    unavailable: dict[str, str] = field(default_factory=dict)


def supplement(
    source_root: Path, run_id: str, materials: list[dict[str, Any]], result: SourceRead
) -> SourceRead:
    visible = []
    original = result.material
    process = original.source.process if original else None
    for item in materials:
        try:
            verified = supplied_material(source_root, item["file"], item["process"])
            require(
                verified.source.evidence[0] == item["primary"],
                "Supplied evidence changed since receipt: " + item["file"],
            )
            require(
                process in (None, item["process"]),
                "Supplied evidence conflicts with the source process",
            )
            process = item["process"]
            visible.append(item)
        except (OSError, ValueError, LookupError) as exc:
            result.unavailable[item["event_ref"]] = str(exc)
    if not visible and original is None:
        return result
    assert process is not None
    source = original.source if original else RetroSource(source_id=run_id, process=process)
    expanded = source.model_copy(
        update={
            "evidence": tuple(dict.fromkeys([*source.evidence, *(r["primary"] for r in visible)]))
        }
    )
    facts = dict(original.facts) if original else {}
    if visible:
        facts["additional_evidence"] = visible
    gaps = list(original.gaps) if original else []
    gaps.extend(f"{ref}: {cause}" for ref, cause in result.unavailable.items())
    result.material = SourceMaterial(source=expanded, facts=facts, gaps=gaps)
    return result
