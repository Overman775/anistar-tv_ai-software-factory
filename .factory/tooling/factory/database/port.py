"""Application-facing operations for one database backend."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from factory.diagnostics.diagnostic_journal import DiagnosticJournal
    from factory.locations import Installation
    from factory.processes.records import Process, ProcessRepository, ProcessRun
    from factory.runtime.history.history_repository import HistoryRepository
    from factory.runtime.knowledge.case_index import CaseIndex
    from factory.runtime.knowledge.lesson_index import LessonIndex
    from factory.runtime.knowledge.lesson_trace_repository import LessonTraceRepository
    from factory.runtime.knowledge.teacher_job_repository import TeacherJobRepository
    from factory.runtime.observability.export_feed import ExportFeed, ObservationReader
    from factory.runtime.packets.repository import PacketRepository
    from factory.runtime.retro.repository import RetroRepository
    from factory.runtime.run_repository import RunRepository


@dataclass(frozen=True)
class Use:
    project: str | None
    id: str
    component: str
    reason: str
    next_action: str

    def public(self) -> dict[str, str | None]:
        return asdict(self)


def process_work(run: ProcessRun) -> list[dict[str, str]]:
    """Positive reservations and unknown outcomes retained in the process journal."""
    work = [
        {
            "kind": "worker",
            "operation": attempt.node,
            "id": attempt.dispatch,
            "status": attempt.status,
        }
        for attempts in run.state.attempts.values()
        for attempt in attempts
        if attempt.status in {"reserved", "running", "unknown"}
    ]
    if run.process != "code-review":
        return work
    facts = run.state.facts
    for field, kind in (("executing", "check"), ("followup_executing", "followup-check")):
        work.extend(
            {"kind": kind, "operation": key, "id": pending["request"], "status": "unsettled"}
            for key, pending in facts.get(field, {}).items()
        )
    work.extend(
        {
            "kind": "mutation-check",
            "operation": key,
            "id": attempt["id"],
            "status": attempt["status"],
        }
        for key, attempts in facts.get("mutations", {}).get("attempts", {}).items()
        for attempt in attempts
        if attempt["status"] in {"running", "missing"}
    )
    return work


class DatabaseBackend(Protocol):
    """A backend supplies all sections together, including the pre-installation guard."""

    @property
    def processes(self) -> ProcessRepository: ...

    @property
    def runs(self) -> RunRepository: ...

    @property
    def history(self) -> HistoryRepository: ...

    @property
    def packets(self) -> PacketRepository: ...

    @property
    def teacher(self) -> TeacherJobRepository: ...

    @property
    def lessons(self) -> LessonIndex: ...

    @property
    def traces(self) -> LessonTraceRepository: ...

    @property
    def cases(self) -> CaseIndex: ...

    @property
    def observations(self) -> ObservationReader: ...

    @property
    def exports(self) -> ExportFeed: ...

    @property
    def diagnostics(self) -> DiagnosticJournal: ...

    @property
    def retro(self) -> RetroRepository: ...

    def inspect_processes(
        self, root: Path, process: Process, run_id: str | None = None
    ) -> list[tuple[ProcessRun, str | None]]: ...

    def has_active_workflow(self, factory_root: Path) -> bool:
        """Check for an active run before changing the venv, without initializing a database."""
        ...

    def maintenance_uses(
        self, installation: Installation, components: frozenset[str]
    ) -> tuple[Use, ...]: ...
