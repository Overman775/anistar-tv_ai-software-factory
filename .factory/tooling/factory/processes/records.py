"""Run and attempt records shared by standalone processes."""

from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from factory.runtime.observability.epic_usage import calculate
from factory.runtime.observability.export_feed import EpicObservation, ProcessUsageObservation
from factory.runtime.observability.usage import (
    Measurement,
    NativeObservation,
    ProcessUsageRow,
    agreed,
    receipt_source_key,
)
from factory.runtime.workflow_core import graph_identity

type Process = Literal["planning", "decompose", "code-review", "meta-retro", "self-improvement"]


def identifier(process: Process, key: str) -> str:
    return process + "-" + graph_identity([process, key])[:28]


def command_identity(event: str, inputs: object) -> str:
    return graph_identity([event, inputs])


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Attempt(Record):
    role: str
    node: str
    dispatch: str
    number: int
    status: Literal["reserved", "running", "unknown", "done", "failed"] = "reserved"
    handle: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    outcome: str | None = None


class PlanningPredecessor(Record):
    run_id: str = Field(pattern=r"^planning-[a-f0-9]{28}$")
    plan_revision: int = Field(gt=0)
    draft_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    record_revision: int = Field(ge=0)


class ProcessState(Record):
    phase: str
    attempts: dict[str, list[Attempt]] = Field(default_factory=dict)
    facts: dict[str, Any] = Field(default_factory=dict)
    paused: str | None = None
    terminal: Literal["completed", "cancelled", "transferred"] | None = None
    otlp_eligible: bool = False
    usage_archive: list[ProcessUsageRow] = Field(default_factory=list)
    usage_gaps: list[str] = Field(default_factory=list)

    def usage(self) -> Iterator[NativeObservation]:
        for attempts in self.attempts.values():
            for attempt in attempts:
                if not attempt.handle:
                    continue
                for evidence in attempt.evidence:
                    if "usage" not in evidence:
                        continue
                    receipt = Measurement.model_validate(evidence["usage"])
                    if receipt.session == attempt.handle:
                        yield NativeObservation.from_receipt(
                            attempt.dispatch, attempt.node, receipt
                        )

    def usage_roles(self) -> dict[str, str]:
        return {
            attempt.dispatch: attempt.role
            for attempts in self.attempts.values()
            for attempt in attempts
            if attempt.handle
        }


class ProcessRun(Record):
    run_id: str
    process: Process
    subject: dict[str, Any]
    definitions: dict[str, str]
    handlers: dict[str, str]
    state: ProcessState
    revision: int


def project_usage(run: ProcessRun) -> tuple[list[ProcessUsageRow], list[str]]:
    """Project resolved measurements from claims, preserving only agreed raw metadata."""
    native = list(run.state.usage())
    project = run.subject.get("project")
    source = ProcessUsageObservation(
        run.run_id,
        run.process,
        project if isinstance(project, str) else None,
        None,
        native,
        run.state.terminal or "active",
        run.state.usage_roles(),
    )
    result = calculate(EpicObservation(source.run, source.project, (), process=source))
    claims: dict[tuple[str, str, str], list[Measurement]] = defaultdict(list)
    for row in native:
        claims[receipt_source_key(row.receipt)].append(row.receipt)
    archive = []
    for line in result.lines:
        session, _, request = line.identity
        scope = "request" if line.model_response else "turn"
        receipts = claims[session[-1], scope, request]
        archive.append(
            ProcessUsageRow(
                dispatch=next(iter(line.owners))[1] if len(line.owners) == 1 else None,
                session=receipts[0].session,
                request=receipts[0].request,
                scope=receipts[0].scope,
                basis=agreed([receipt.basis for receipt in receipts]) or "unknown",
                provider=line.attribution.provider,
                model=line.attribution.model,
                cost=line.charge,
                counters=dict(sorted(line.counters.items())),
                raw=agreed([receipt.usage for receipt in receipts]),
                baseline=agreed([receipt.previous_usage for receipt in receipts]),
            )
        )
    return archive, list(result.gaps)


class ProcessRepository(Protocol):
    def review_request(
        self, root: Path, request: str, authority: str, *, active_run: str | None = None
    ) -> str | None: ...
    def add_review_evidence(
        self, root: Path, scope: str, request: str, data: dict[str, Any]
    ) -> str: ...
    def review_evidence(self, root: Path, scope: str) -> list[dict[str, Any]]: ...
    def review_cycles(self, root: Path, scope: str) -> list[dict[str, Any]]: ...
    def exists(self, root: Path, run_id: str) -> bool: ...
    def create(self, root: Path, run: ProcessRun) -> ProcessRun: ...
    def get(self, root: Path, run_id: str) -> ProcessRun: ...
    def receipt(self, root: Path, run_id: str, key: str, command: str) -> dict[str, Any] | None: ...
    def save(
        self,
        root: Path,
        run: ProcessRun,
        key: str,
        command: str,
        event: str,
        result: dict[str, Any],
        *,
        predecessor: ProcessRun | None = None,
    ) -> None: ...
    def history(self, root: Path, run_id: str) -> list[dict[str, Any]]: ...
