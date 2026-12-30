"""Validate persisted state at read and write boundaries."""

from pydantic import TypeAdapter, ValidationError

from factory.runtime.contracts import Report, ReportDraft, State
from factory.runtime.workflow_core import Invalid, require
from factory.validation import validation_message

STATE = TypeAdapter[State](State)


def parse_state(value: object) -> State:
    try:
        state = STATE.validate_python(value)
    except ValidationError as exc:
        raise Invalid(validation_message("Invalid persisted state", exc, STATE)) from None
    if start := state.get("improvement_start"):
        sources = list(state["graph"]["sources"].values())
        tasks = list(state["graph"]["tasks"].values())
        require(
            state["origin"] == "direct"
            and state["config"]["execution"]["workspace"] == "shared"
            and len(sources) == len(tasks) == 1
            and sources[0]["kind"] == "local_task"
            and sources[0]["execution_mode"] == "single_task"
            and sources[0].get("path")
            == f".factory/memory/self-improvement/{start['parent']}/task.md"
            and sources[0]["content_hash"] == start["source_sha256"]
            and set(tasks[0]["scope"]) == start["files"].keys(),
            "Self-improvement requires its original child source and exact approved scope",
        )
    return state


REPORT = TypeAdapter[Report](Report)


def parse_report(value: object) -> Report:
    try:
        return REPORT.validate_python(value)
    except ValidationError as exc:
        raise Invalid(validation_message("Invalid workflow report", exc, REPORT)) from None


DRAFT = TypeAdapter[ReportDraft](ReportDraft)


def parse_report_draft(value: object) -> ReportDraft:
    try:
        return DRAFT.validate_python(value)
    except ValidationError as exc:
        raise Invalid(validation_message("Invalid workflow report draft", exc, DRAFT)) from None
