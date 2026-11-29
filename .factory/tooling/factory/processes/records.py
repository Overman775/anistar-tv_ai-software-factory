"""Run and attempt records shared by standalone processes."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from factory.runtime.observability.usage import Measurement, NativeObservation

type Process = Literal["planning", "decompose", "code-review", "meta-retro", "self-improvement"]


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


class ProcessState(Record):
    phase: str
    attempts: dict[str, list[Attempt]] = Field(default_factory=dict)
    facts: dict[str, Any] = Field(default_factory=dict)
    paused: str | None = None
    terminal: Literal["completed", "cancelled"] | None = None
    otlp_eligible: bool = False
    usage_archive: str | None = None

    def usage(self) -> Iterator[NativeObservation]:
        seen: set[tuple[str, str]] = set()
        for attempts in self.attempts.values():
            for attempt in attempts:
                if not attempt.handle:
                    continue
                for evidence in attempt.evidence:
                    if "usage" not in evidence:
                        continue
                    receipt = Measurement.model_validate(evidence["usage"])
                    key = receipt.session, receipt.request
                    if key not in seen:
                        seen.add(key)
                        yield NativeObservation.from_receipt(
                            attempt.dispatch, attempt.node, receipt
                        )


class ProcessRun(Record):
    run_id: str
    process: Process
    subject: dict[str, Any]
    definitions: dict[str, str]
    handlers: dict[str, str]
    state: ProcessState
    revision: int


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
    ) -> None: ...
    def history(self, root: Path, run_id: str) -> list[dict[str, Any]]: ...
