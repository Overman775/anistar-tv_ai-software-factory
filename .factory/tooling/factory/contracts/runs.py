"""Public run control and observation contracts."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING, Literal, Protocol, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from pathlib import Path

    from factory.isolated_runs.contracts import Request
    from factory.runtime.contracts import Assignment, Report


@dataclass(frozen=True)
class CallContext:
    factory_id: str
    actions: frozenset[str]


@dataclass(frozen=True)
class CheckoutSubmitContext:
    """Submission authority issued for the already verified local checkout."""

    checkout: Path


class RunAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    factory_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)


class _PublicProjection(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)


class _UsageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class UsageTime(_UsageRecord):
    seconds: float | None
    measured: int
    eligible: int


class TokenUsage(_UsageRecord):
    tokens: int | None
    unallocated_tokens: int | None
    measured_receipts: int
    observed_receipts: int
    measured_attempts: int
    eligible_attempts: int
    shared_sessions: int


class RunWorkRef(_UsageRecord):
    run_id: str
    id: str


class UsageAttempt(RunWorkRef):
    outcome: str | None


class UsageCharge(_UsageRecord):
    amount: float
    currency: str


class UsageReceipt(_UsageRecord):
    id: str
    scope: str
    owners: tuple[RunWorkRef, ...]
    role: str | None
    provider: str | None
    model: str | None
    counters: dict[str, int | None]
    charge: UsageCharge | None
    model_response: bool


class UsageWait(_UsageRecord):
    measured_seconds: float | None
    incomplete: int


class RunWaitUsage(_UsageRecord):
    run: dict[str, UsageWait]
    workers: dict[str, dict[str, UsageWait]]


class RunUsage(_UsageRecord):
    run_id: str
    project_id: str
    outcomes: dict[str, str]
    accepted_tasks: tuple[RunWorkRef, ...]
    attempts: tuple[UsageAttempt, ...]
    repairs: tuple[RunWorkRef, ...]
    commands: tuple[RunWorkRef, ...]
    token_usage: TokenUsage
    tokens_by_outcome: dict[str, int | None]
    receipts: tuple[UsageReceipt, ...]
    tariff_estimate: None = None
    elapsed: UsageTime
    attempt_time: UsageTime
    command_time: UsageTime
    waits: dict[str, RunWaitUsage]
    model_responses: int | None
    parent_model_responses: int | None
    parent_wait_model_responses: int | None
    reconciliations: int
    automatic_recoveries: int | None
    owner_actions: int
    teacher_jobs: tuple[str, ...]
    gaps: tuple[str, ...]


class ProposalResult(_PublicProjection):
    id: str = Field(pattern=r"^[0-9a-f]{64}$")


class ApplyCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    key: str = Field(min_length=1, max_length=200)
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultPreview(_PublicProjection):
    run_id: str
    accepted_sha: str | None = None
    result_ref: str | None = None
    paths: tuple[str, ...] = ()
    diff: str = ""
    diff_truncated: bool = False
    choices: tuple[Literal["keep", "apply", "branch"], ...] = ()
    preview_sha256: str | None = None
    apply_state: Literal["applied", "pending"] | None = None
    message: str | None = None


class AppliedResult(_PublicProjection):
    run_id: str
    accepted_sha: str
    result_ref: str
    key: str
    preview_sha256: str
    state: Literal["applied", "reconcile"]
    paths: tuple[str, ...]
    combined_checks: Literal["required"] | None = None
    combined_sha256: str | None = None
    message: str | None = None


class CombinedCheckResult(_PublicProjection):
    run_id: str
    accepted_sha: str
    combined_sha256: str
    check_id: str
    command_sha256: str
    outcome: Literal["PASS", "FAIL", "BLOCKED"]
    exit_code: int | None
    selected: int | None = None
    completed: int | None = None
    skipped: int | None = None
    diagnostic: str | None = None
    stdout: str
    stderr: str
    receipt: str


class RunDelivery(_PublicProjection):
    kind: Literal["branch", "pr"]
    branch: str | None = None
    base: str | None = None
    remote: str | None = None


class RunRequestView(_PublicProjection):
    key: str
    mode: Literal["worktree", "container"] | None = None
    predecessor: str | None = None
    delivery: RunDelivery | None = None
    host: str | None = None
    snapshot: str | None = None
    include: list[str] = Field(default_factory=list)
    accept_local_commit: bool = False


class RunBase(_PublicProjection):
    commit: str
    branch: str | None = None


class RunResult(_PublicProjection):
    outcome: Literal["completed", "failed", "cancelled"]
    reason: str
    accepted_sha: str | None = None


class RunQuestion(_PublicProjection):
    id: str
    text: str
    purpose: Literal["choice", "final-failure"]
    opened_at: float | None = None


class RunWorkerQuestion(_PublicProjection):
    id: str
    text: str
    task_id: str | None = None
    node_id: str | None = None
    waiting_generation: str | None = None
    purpose: Literal["choice", "final-failure"]
    dispatch_id: str
    epoch: int
    delivery: Literal["open", "saved", "unknown", "accepted", "closed", "expired"]
    opened_at: float | None = None
    answer_deadline: float | None = None


class RunNode(_PublicProjection):
    status: str
    attempt: int
    dispatch_id: str | None = None


class RunJournal(_PublicProjection):
    revision: int
    status: Literal["active", "completed", "cancelled"]
    nodes: dict[str, RunNode]


class RunDiagnostic(_PublicProjection):
    run_id: str
    stage: str
    exit_code: int
    stderr_tail: str
    stderr_empty: bool
    truncated: bool
    command: str


class RunArtifact(TypedDict):
    path: str
    kind: str
    bytes: int
    sha256: str
    node_id: str | None
    dispatch_id: str | None


class RunReport(RunArtifact):
    assignment: Assignment
    report: Report


class RunProviderPause(_PublicProjection):
    kind: Literal["rate_limit", "authorization", "retry"]
    resume_after: float | None = None


class RunRoleRoute(_PublicProjection):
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
    provider_pause: RunProviderPause | None = None
    provider_pause_ended: bool = False


class RunMetrics(_PublicProjection):
    image_present_before: bool | None = None
    image_pull_seconds: float | None = None
    create_seconds: float | None = None
    last_preparation_stage: str | None = None
    start_seconds: float | None = None
    checkout_seconds: float | None = None
    checkout_ready_at: float | None = None
    setup_seconds: float | None = None
    venv_ready_from_image: bool | None = None
    environment_check_seconds: float | None = None
    profile_check_seconds: float | None = None
    missed_observations: int | None = None
    last_missed_observation_at: float | None = None
    observed_at: float | None = None
    memory_mib: float | None = None
    memory_limit_mib: float | None = None
    cpu_seconds: float | None = None
    network_rx_bytes: int | None = None
    peak_memory_mib: float | None = None
    initial_rx_bytes: int | None = None
    preparation_rx_bytes: int | None = None
    maximum_other_slots: int | None = None
    exit_code: int | None = None
    oom_killed: bool | None = None


class RunSnapshot(_PublicProjection):
    id: str
    request: RunRequestView
    definition_sha256: str
    config_path: str
    mode: Literal["shared", "worktree", "container"]
    image: str | None = None
    overlay_sha256: str | None = None
    base: RunBase | None = None
    source_branch: str | None = None
    original_head: str | None = None
    private_start: bool = False
    predecessor: str | None = None
    stage: str
    reserved: bool = False
    created_at: float
    admitted_at: float | None = None
    preparation_at: float | None = None
    prepared_at: float | None = None
    started_at: float | None = None
    first_worker_at: float | None = None
    finished_at: float | None = None
    journal: str | None = None
    journal_status: RunJournal | None = None
    start_requested: bool = False
    stop_reason: str | None = None
    reason: str | None = None
    result: RunResult | None = None
    result_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    question: RunQuestion | None = None
    questions: list[RunWorkerQuestion] = Field(default_factory=list)
    cleanup_requested: bool = False
    delete_requested: bool = False
    delete_acknowledged: bool = False
    create_count: int = 0
    admission_blocked: bool = False
    start_confirmed: bool = False
    stop_applied: bool = False
    lost_resource: bool = False
    platform: str | None = None
    answer_at: float | None = None
    question_at: float | None = None
    diagnostic: RunDiagnostic | None = None
    recovery_hold: str | None = None
    wait_reason: str | None = None
    routes: list[RunRoleRoute] = Field(default_factory=list)
    metrics: RunMetrics = Field(default_factory=RunMetrics)
    deliveries: dict[str, str] = Field(default_factory=dict)
    delivery_error: str | None = None
    requested_delivery_done: bool = False
    apply_state: Literal["applied", "pending"] | None = None
    next_action: str
    answer_deadline: float | None = None
    answer_timeout: int | None = None
    answer_expiry_pending: bool = False


class RunMaintenance(_PublicProjection):
    draining: bool
    reserved_runs: int


class RunSummary(RunSnapshot):
    address: RunAddress
    maintenance: RunMaintenance | None = None
    project_id: str | None = None
    intake: Literal["pending", "accepted"] | None = None


@dataclass(frozen=True)
class RunSubmission:
    address: RunAddress
    summary: RunSummary


class RunUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    data: dict[str, object]


FACT_PAGE_LIMIT = 64
FACT_FRAME_BYTES = 32 * 1024
# Reserve the page envelope, LF, and all digits of a 64-bit signed sequence.
FACT_PAGE_BYTES = FACT_FRAME_BYTES - len(b'{"seq":9223372036854775807,"kind":"page","payload":}\n')
_LEDGER_FIELDS = frozenset({"at", "node", "dispatch_id", "stage", "status", "request_id"})
_CHECKOUT_FIELDS = _LEDGER_FIELDS | {"task", "reason"}
_QUESTION_FIELDS = _LEDGER_FIELDS | {"task"}


def ledger_fields(kind: str) -> frozenset[str]:
    if kind.startswith("task_checkout_"):
        return _CHECKOUT_FIELDS
    if kind == "pilot_question":
        return _QUESTION_FIELDS
    return _LEDGER_FIELDS


def ledger_source_id(run_id: str, index: int) -> str:
    return f"ledger:{run_id}:{index}"


def same_ledger_fact(first: RunUpdate, second: RunUpdate) -> bool:
    return (
        first.source_id == second.source_id
        and first.kind == second.kind
        and first.data.keys() == second.data.keys()
        and all(
            type(value) is type(second.data[key]) and value == second.data[key]
            for key, value in first.data.items()
        )
    )


class LedgerFact(RunUpdate):
    """The flat public projection of a single source event."""

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if self.kind == "checkpoint" or not self.data.keys() <= ledger_fields(self.kind):
            raise ValueError("Invalid Ledger fact fields")
        at = self.data.get("at")
        if type(at) is not int and (type(at) is not float or not isfinite(at)):
            raise ValueError("Ledger fact must have a finite timestamp")
        if any(
            key != "at" and value is not None and type(value) is not str
            for key, value in self.data.items()
        ):
            raise ValueError("Invalid Ledger fact value type")
        return self


class FactSource(BaseModel):
    """Identity of a runner already selected through a verified route."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    address: RunAddress
    resource_id: str = Field(min_length=1)
    start_attempt_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    generation: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class FactPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    start: int = Field(ge=0)
    head: int = Field(ge=0, le=2**63 - 1)
    facts: tuple[LedgerFact, ...] = Field(max_length=FACT_PAGE_LIMIT)

    @property
    def end(self) -> int:
        return self.start + len(self.facts)

    @model_validator(mode="after")
    def check_range_and_size(self) -> Self:
        if self.end > self.head or not self.facts and self.start != self.head:
            raise ValueError("Invalid Ledger fact page range")
        if len(self.model_dump_json().encode()) > FACT_PAGE_BYTES:
            raise ValueError("Ledger fact page exceeds its byte limit")
        return self


class RunEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    address: RunAddress
    source_id: str
    cursor: str
    kind: str
    data: dict[str, object]


class RunEventFact(_PublicProjection):
    at: float | int | None = None
    event: str | None = None
    node: str | None = None
    task: str | None = None
    dispatch_id: str | None = None
    stage: str | None = None
    status: str | None = None
    request_id: str | None = None
    text: str | None = None
    reason: str | None = None
    question_id: str | None = None
    command_id: str | None = None


class PublicRunEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    address: RunAddress
    source_id: str
    cursor: str
    kind: str
    data: RunSnapshot | RunEventFact


class AnswerCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    command_id: str
    question_id: str
    dispatch_id: str
    epoch: int
    answer: str
    authorize_failure: bool
    state: str
    reason: str | None = None


class OwnerAnswerReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    command_id: str
    question_id: str
    state: Literal["recorded", "ledger_recorded", "unknown"]


class WorkerAnswerResult(_PublicProjection):
    kind: Literal["worker"] = "worker"
    command_id: str
    question_id: str
    dispatch_id: str
    epoch: int
    authorize_failure: bool
    state: Literal["recorded", "unknown", "accepted", "rejected"]
    reason: str | None = None


@dataclass(frozen=True)
class OwnerAnswerResult:
    summary: RunSummary
    receipt: OwnerAnswerReceipt | None
    kind: Literal["owner"] = "owner"


type AnswerResult = WorkerAnswerResult | OwnerAnswerResult


class RunReader(Protocol):
    def get(self, context: CallContext, address: RunAddress) -> RunSummary: ...
    def events(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> list[PublicRunEvent]: ...
    def watch(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> Generator[PublicRunEvent]: ...


class RunControl(Protocol):
    def submit(
        self,
        context: CallContext | CheckoutSubmitContext,
        factory_id: str | None,
        config: str,
        request: Request,
    ) -> RunSubmission: ...
    def list(
        self, context: CallContext, factory_id: str, limit: int | None = None
    ) -> list[RunSummary]: ...
    def get(self, context: CallContext, address: RunAddress) -> RunSummary: ...
    def artifacts(self, context: CallContext, address: RunAddress) -> Sequence[RunArtifact]: ...
    def report(
        self,
        context: CallContext,
        address: RunAddress,
        node: str,
        dispatch: str,
    ) -> RunReport: ...
    def export_artifact(
        self,
        context: CallContext,
        address: RunAddress,
        path: str,
        output: Path,
    ) -> RunArtifact: ...
    def verify(self, context: CallContext, address: RunAddress) -> dict[str, object]: ...
    def export(
        self, context: CallContext, address: RunAddress, output: Path
    ) -> dict[str, object]: ...
    def logs(self, context: CallContext, address: RunAddress) -> dict[str, object]: ...
    def watch(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> Generator[PublicRunEvent]: ...
    def answer(
        self,
        context: CallContext,
        address: RunAddress,
        question_id: str,
        text: str,
        authorize_failure: bool = False,
    ) -> AnswerResult: ...
    def stop(self, context: CallContext, address: RunAddress, reason: str) -> RunSummary: ...
    def result(self, context: CallContext, address: RunAddress) -> ResultPreview: ...
    def apply(
        self, context: CallContext, address: RunAddress, command: ApplyCommand
    ) -> AppliedResult: ...
    def check_result(
        self, context: CallContext, address: RunAddress, check_id: str
    ) -> CombinedCheckResult: ...
