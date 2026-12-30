"""Committed observations and durable per-receiver delivery checkpoints."""

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, Protocol

from factory.runtime.knowledge.lesson_trace_repository import SearchRow
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.observability.acp_tools import ToolSummary
from factory.runtime.observability.acpx_usage import Session
from factory.runtime.observability.observations import ReportReference
from factory.runtime.observability.usage import NativeObservation


class RunEvent(NamedTuple):
    kind: str
    at: float
    node: str | None
    dispatch: str | None
    outcome: str | None
    status: str | None
    role: str | None
    harness: str | None
    stage: str | None
    decision: str | None
    target: str | None
    task: str | None = None
    repair_node: str | None = None


class Correction(NamedTuple):
    node: str
    decision: str
    from_profile: str
    to_profile: str
    cause: str
    author_dispatch: str
    evidence_node: str
    evidence_dispatch: str


class LessonApplication(NamedTuple):
    dispatch: str
    lesson: str
    revision: str
    outcome: str
    search: int | None
    search_uid: str | None


@dataclass
class TransportCall:
    ordinal: int
    dispatch: str
    node: str
    operation: str
    start: float
    end: float | None = None
    outcome: str = "unconfirmed"
    exit_code: int | None = None
    stale: bool = False
    tools: ToolSummary | None = None


class CheckObservation(NamedTuple):
    execution: str
    dispatch: str
    node: str
    check: str
    start: float | None
    end: float | None
    status: str
    exit_code: int | None
    source_run: str | None = None


@dataclass(frozen=True)
class RunUsageEvidence:
    events: list[RunEvent]
    sessions: list[Session]
    native: list[NativeObservation]
    review_checks: list[CheckObservation]
    gaps: tuple[str, ...]


@dataclass(frozen=True)
class RunObservation:
    run: str
    project: str | None
    status: str
    at: str | None
    events: list[RunEvent]
    corrections: list[Correction]
    current_dispatches: set[str]
    applications: list[LessonApplication]
    sessions: list[Session]
    transports: list[TransportCall]
    checks: list[CheckObservation]
    reports: dict[str, ReportReference]
    native: list[NativeObservation] = field(default_factory=list)
    gaps: tuple[str, ...] = ()
    usage_evidence: RunUsageEvidence | None = None

    def for_usage(self) -> RunObservation:
        if (source := self.usage_evidence) is None:
            return self
        return replace(
            self,
            events=source.events,
            sessions=source.sessions,
            native=source.native,
            checks=self.checks + source.review_checks,
            gaps=self.gaps + source.gaps,
            usage_evidence=None,
        )


@dataclass(frozen=True)
class SearchObservation:
    uid: str
    at: str
    project: str | None
    search: SearchRow


@dataclass(frozen=True)
class TeacherObservation:
    uid: str
    at: str
    project: str | None
    key: str
    created: str
    job: TeacherJob


@dataclass(frozen=True)
class ProcessUsageObservation:
    run: str
    process: str
    project: str | None
    at: str | None
    native: list[NativeObservation]
    status: str = "active"
    dispatch_roles: dict[str, str] = field(default_factory=dict)


type ObservationSource = (
    RunObservation | SearchObservation | TeacherObservation | ProcessUsageObservation
)


class MissingObservationSource(LookupError):
    """The record needed to produce an observation is unavailable."""


class ExportEvent(NamedTuple):
    sequence: int
    event_id: str
    observation: ObservationSource


class TraceCursor(NamedTuple):
    sequence: int = 0
    span_offset: int = 0
    pending_digest: str | None = None


type WaitTotals = dict[str, dict[str, float | int | None]]


class RunWaitObservation(NamedTuple):
    run: WaitTotals
    workers: dict[str, WaitTotals]


@dataclass(frozen=True)
class EpicObservation:
    """One authorized local scope. Sources are already linked by the reader."""

    root: str
    project: str | None
    runs: tuple[RunObservation, ...]
    teachers: tuple[TeacherObservation, ...] = ()
    gaps: tuple[str, ...] = ()
    process: ProcessUsageObservation | None = None
    waits: dict[str, RunWaitObservation] = field(default_factory=dict)


class ObservationReader(Protocol):
    def read_run(
        self, root: Path, run: str, *, expected_project: str | None = None
    ) -> list[ObservationSource]: ...
    def read_epic(self, root: Path, run: str, *, expected_project: str) -> EpicObservation: ...


class ExportFeed(Protocol):
    def exists(self, root: Path) -> bool: ...
    def checkpoint(self, root: Path, key: str) -> tuple[TraceCursor, int]: ...
    def next_event(self, root: Path, after: int, until: int) -> ExportEvent | None:
        """Read the next queued event, raising MissingObservationSource if its record is absent."""
        ...

    def save_cursor(self, root: Path, key: str, cursor: TraceCursor) -> None: ...
