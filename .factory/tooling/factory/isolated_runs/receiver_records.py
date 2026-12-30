"""Strict record types for run observations and receiver command receipts."""

import re
from typing import Literal

from pydantic import Field

from factory.contracts.admission import WorkerEvidence, WorkerScope
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import (
    JournalStatus,
    PilotQuestionView,
    Question,
    Record,
    Result,
    RunID,
)
from factory.runtime.transport.streams import ProviderPause

RECEIPT_ID = re.compile(r"[a-f0-9]{32}")
EXECUTION_ID = re.compile(r"[a-f0-9]{64}")


class StartReceipt(Record):
    run_id: RunID
    resource_id: str
    start_attempt_id: str


class AnswerDelivery(Record):
    command_id: str
    state: Literal["unknown", "rejected"]
    reason: str | None = None


class CommandProgress(Record):
    execution_id: str
    stage: str
    remaining_seconds: float | None = None
    overdue: bool | None = None


class RoleRoute(Record):
    dispatch_id: str
    role: str | None = None
    profile: str | None = None
    requested_model: str | None = None
    requested_provider: str | None = None
    requested_runner: Literal["native", "acpx", "pydantic"] | None = None
    requested_connection: str | None = None
    confirmed_model: str | None = None
    confirmed_provider: str | None = None
    confirmed_runner: Literal["native", "acpx", "pydantic"] | None = None
    confirmed_connection: str | None = None
    provider_pause: ProviderPause | None = None
    provider_pause_ended: bool = False


class ObservationView(Record):
    run_id: str | None = None
    process: str
    abrupt_exit: bool = False
    journal: str | None = None
    result: Result | None = None
    question: Question | None = None
    questions: list[PilotQuestionView] = Field(default_factory=list)
    first_worker_at: float | None = None
    journal_status: JournalStatus | None = None
    unresolved_nodes: list[str] = Field(default_factory=list)
    obsolete_workers: list[str] = Field(default_factory=list)
    settled_workers: list[str] = Field(default_factory=list)
    start_receipt: StartReceipt | None = None
    worker_requests: list[Lease] = Field(default_factory=list)
    held_worker_requests: list[str] = Field(default_factory=list)
    worker_scope: WorkerScope | None = None
    worker_evidence: list[WorkerEvidence] = Field(default_factory=list)
    worker_confirmations_pending: list[str] = Field(default_factory=list)
    stop_applied: bool = False
    last_event: str | None = None
    last_progress_at: float | None = None
    active_commands: list[CommandProgress] = Field(default_factory=list)
    role_routes: list[RoleRoute] = Field(default_factory=list)


class Observation(ObservationView):
    """Current one-shot contract, retained until the event cutover."""

    facts: list[dict[str, object]] = Field(default_factory=list)


class Process(Record):
    pid: int
    started: str


class RecoveryReceipt(Record):
    scope: WorkerScope
    state: Literal["alive", "requested"]
    previous: Process
    checkpoint: str | None = None


class RecoveryLaunch(Record):
    request: RecoveryReceipt
    process: Process
