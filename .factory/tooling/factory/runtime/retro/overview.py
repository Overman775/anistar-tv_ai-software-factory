"""Arrival-ordered work for a manual overview. Only accepted evidence advances the cursor."""

from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.runtime.retro.models import Identifier, Record, RepoPath, Text


class SourceEvent(BaseModel):
    run_id: str
    sequence: int
    supplemental_order: int = 0
    at: float
    kind: str
    reference: str


class OwnerQuestion(BaseModel):
    model_config = ConfigDict(extra="allow")
    run_id: str
    key: str
    question: str
    teacher_event: str | None = None


class Overview(BaseModel):
    events: list[SourceEvent] = Field(default_factory=list)
    questions: list[OwnerQuestion] = Field(default_factory=list)
    gaps: dict[str, str] = Field(default_factory=dict)


@dataclass
class Queue:
    events: list[SourceEvent]
    ignored: list[str]
    arrivals: list[str]
    pending: dict[str, list[str]]


def select(overview: Overview, history: list[dict[str, Any]], now: float) -> Queue:
    accepted: set[str] = set()
    for cycle in history:
        accepted.update(cycle["ignored"])
        accepted.update(cycle["accepted"])
    previous_sources = set(
        channel
        for cycle in history
        for channel in cycle.get(
            "enumerated_sources",
            ["workflow-list", "supplemental-evidence"] if cycle["enumerated"] else [],
        )
    )
    since = history[0].get("since", now - 7 * 86400) if history else now - 7 * 86400
    # Preserve the observed arrival order of any backlog even when new evidence is backdated.
    arrivals = dict.fromkeys(ref for cycle in history for ref in cycle.get("arrivals", ()))
    order = {ref: offset for offset, ref in enumerate(arrivals)}
    ordered = sorted(
        overview.events,
        key=lambda e: (
            order.get(e.reference, len(order)),
            e.sequence,
            e.supplemental_order,
        ),
    )
    first_arrival: dict[str, int] = {}
    newest: dict[str, SourceEvent] = {}
    pending: dict[str, list[str]] = {}
    ignored = []
    for arrival, event in enumerate(ordered):
        if event.reference in accepted:
            continue
        channel = (
            "supplemental-evidence" if event.reference.startswith("evidence:") else "workflow-list"
        )
        if channel not in previous_sources and event.at < since:
            ignored.append(event.reference)
            continue
        first_arrival.setdefault(event.run_id, arrival)
        newest[event.run_id] = event
        pending.setdefault(event.run_id, []).append(event.reference)
    return Queue(
        [newest[key] for key in sorted(newest, key=first_arrival.__getitem__)],
        ignored,
        [e.reference for e in ordered if e.reference not in order],
        pending,
    )


def weekly_summary(events: list[SourceEvent], selected: SourceEvent) -> dict[str, Any]:
    start = selected.at - 7 * 86400
    prior = [e for e in events if e.run_id != selected.run_id and start <= e.at <= selected.at]
    return {
        "from": start,
        "through": selected.at,
        "run_count": len({e.run_id for e in prior}),
        "counts": dict(Counter(e.kind for e in prior)),
        "examples": [
            {"run_id": e.run_id, "event": e.kind, "reference": e.reference}
            for e in sorted(prior, key=lambda e: (e.at, e.sequence), reverse=True)[:5]
        ],
    }


class SuppliedEvent(Record):
    run_id: Identifier
    process: Identifier
    kind: Literal["incident", "owner-question", "owner-answer"]
    file: RepoPath
    description: Text
    key: Identifier | None = None

    @model_validator(mode="after")
    def question_reference(self) -> Self:
        if (self.kind != "incident") != bool(self.key):
            raise ValueError("An owner question or answer requires its exact opening key")
        return self
