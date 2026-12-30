"""Immutable terminal report and assignment references."""

from pathlib import Path

from pydantic import ConfigDict, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from factory.database.provider import current_database
from factory.runtime.contracts import (
    Assignment,
    Dispatch,
    Node,
    Report,
    ReportRef,
    State,
    agent_key,
)
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.history.document import render
from factory.runtime.history.history_repository import HistoryRepository
from factory.runtime.history.task_records import _evidence_path
from factory.runtime.reports.finish_requirements import FinishRequirements
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require
from factory.validation import validation_message


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class HistoricalReport(TypedDict):
    assignment: Assignment
    report: Report


ASSIGNMENT = TypeAdapter[Assignment](Assignment)
HISTORY = TypeAdapter[HistoricalReport](HistoricalReport)
REFERENCE = TypeAdapter[ReportRef](ReportRef)


def validated_body(value: object) -> HistoricalReport:
    try:
        body = HISTORY.validate_python(value)
    except ValidationError as exc:
        raise Invalid(validation_message("Invalid historical report", exc, HISTORY)) from None
    return body


def assignment(state: State, node: Node, requirements: FinishRequirements) -> Assignment:
    task = state["graph"]["tasks"][node["task"]]
    source = state["graph"]["sources"][task["source"]]
    return ASSIGNMENT.validate_python(
        {
            "task": task,
            "source": source,
            "node": node,
            "requirements": requirements,
            "agent": state["graph"]["agents"][agent_key(node)],
            "policy_hash": state["config"]["_project"]["hash"],
        }
    )


def prepare(state: State, dispatch: Dispatch, report: Report) -> tuple[ReportRef, Artifact]:
    body = validated_body({"assignment": dispatch["assignment"], "report": report})
    checksum = graph_identity(body)
    name = (
        f".factory/memory/history/{state['run_id']}/reports/"
        f"{report['node_id']}-{report['dispatch_id']}-{checksum}.md"
    )
    data = render(body)
    ref: ReportRef = {
        "run_id": state["run_id"],
        "node_id": report["node_id"],
        "dispatch_id": report["dispatch_id"],
        "path": name,
        "sha256": digest(data),
        "content_identity": checksum,
    }
    return ref, Artifact(name, "report", data, ref["node_id"], ref["dispatch_id"], document=body)


def reference(raw: object) -> ReportRef:
    try:
        return REFERENCE.validate_python(raw)
    except ValidationError as exc:
        raise Invalid(validation_message("Invalid report reference", exc, REFERENCE)) from None


def read(root: Path, raw: object, *, history: HistoryRepository | None = None) -> HistoricalReport:
    ref = reference(raw)
    path = _evidence_path(ref["path"])
    history = current_database().history if history is None else history
    require(
        path.startswith(f".factory/memory/history/{ref['run_id']}/reports/"),
        "Wrong report artifact owner",
    )
    data, original = history.evidence_document(
        root.resolve(), ref["run_id"], path, ref["sha256"], "report"
    )
    return verify_document(ref, data, original)


def verify_document(ref: ReportRef, data: bytes, original: object) -> HistoricalReport:
    require(digest(data) == ref["sha256"], "Report reference digest mismatch")
    return verify_reference(ref, original)


def verify_reference(ref: ReportRef, original: object) -> HistoricalReport:
    body = validated_body(original)
    # The receipt binds the rendering of the original, including absent optional fields.
    require(
        digest(render(original)) == ref["sha256"],
        "Historical report differs from its graph document",
    )
    require(graph_identity(original) == ref["content_identity"], "Report content identity mismatch")
    report = body["report"]
    assignment_data = body["assignment"]
    require(
        report["run_id"] == ref["run_id"]
        and report["node_id"] == ref["node_id"] == assignment_data["node"]["id"]
        and report["dispatch_id"] == ref["dispatch_id"]
        and report["task_id"] == assignment_data["node"]["task"]
        and report["slice_id"] == assignment_data["task"]["slice"]
        and report["source_hash"] == assignment_data["source"]["hash"],
        "Report reference or assignment identity mismatch",
    )
    return body


def historical(
    root: Path,
    state: State,
    node_id: str,
    dispatch_id: str,
    *,
    history: HistoryRepository | None = None,
) -> HistoricalReport:
    return read(root, historical_reference(state, node_id, dispatch_id), history=history)


def historical_reference(state: State, node_id: str, dispatch_id: str) -> ReportRef:
    ref = state.get("report_index", {}).get(dispatch_id)
    require(
        ref is not None
        and ref["node_id"] == node_id
        and ref["dispatch_id"] == dispatch_id
        and ref["run_id"] == state["run_id"],
        "Unknown historical dispatch",
    )
    assert ref is not None
    return ref
