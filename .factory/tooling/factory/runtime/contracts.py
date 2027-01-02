"""Data retained by the workflow runtime and shared with its consumers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, NotRequired, Required

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, with_config
from pydantic_core import PydanticCustomError
from typing_extensions import TypedDict

from factory.checks.command import CommandExecution
from factory.checks.contracts import (
    CheckId,
    CheckSpec,
    ExecutableCheck,
    ObservationAssessor,
    TestSelection,
)
from factory.gates.gate_contract import GateResult
from factory.project.contracts import BoundaryGate, Policy
from factory.review.protocol.shapes import ImprovementStart, ReviewReportRef
from factory.runtime.commands.verification import Verification
from factory.tasks.contracts import Criterion, Task

Nonblank = Annotated[str, StringConstraints(pattern=r"\S")]
Alias = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")]
Positive = Annotated[int, Field(gt=0)]
Budget = Annotated[int, Field(ge=0)]


@dataclass(frozen=True)
class WorkerTransportCapabilities:
    continued_identity: bool
    context_retention: bool
    ordered_delivery: bool
    stop: bool


def terminal_true(value: bool) -> bool:
    if not value:
        raise ValueError("terminal must be true")
    return value


Terminal = Annotated[bool, AfterValidator(terminal_true)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckEvidence(TypedDict, total=False):
    """Reported evidence, including observations and incomplete additional checks."""

    id: Required[Nonblank]
    kind: str
    category: str
    criteria: list[str]
    method: str
    assessor: ObservationAssessor
    execution: CommandExecution
    result: str
    evidence: str
    command: list[str] | str | None
    exit_code: int | None
    receipt: str
    execution_id: str
    cwd: str
    stdout: str
    stderr: str
    reason: str
    resolution: dict[str, str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportedCheckRuntime(TypedDict):
    python: Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")]
    executable: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class CommandResult(ExecutableCheck):
    command: list[str] | str
    cwd: str
    exit_code: int | None
    result: Literal["PASS", "FAIL", "BLOCKED"]
    evidence: Nonblank
    execution_id: Nonblank
    reason: NotRequired[Nonblank]
    reported_runtime: NotRequired[ReportedCheckRuntime]


def separate_check_evidence(check: CommandResult | CheckEvidence) -> CommandResult | CheckEvidence:
    # Old reports may include null command or exit-code fields on an observation.
    data = dict(check)
    runner_fields = ("command", "cwd", "execution", "execution_id", "exit_code", "receipt")
    if data.get("kind") == "observation":
        if any(data.get(field) is not None for field in runner_fields):
            raise PydanticCustomError(
                "observation_command_fields",
                "Observation cannot contain a runner receipt or command fields",
            )
    elif "assessor" in data:
        raise PydanticCustomError("command_assessor", "Only an observation can name an assessor")
    return check


CheckResult = Annotated[CommandResult | CheckEvidence, AfterValidator(separate_check_evidence)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PendingCheck(TypedDict):
    id: CheckId
    execution_id: Nonblank
    result: Literal["RUNNING"]


Stage = Literal["explore", "work", "docs", "verify", "review", "accept"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ExternalApproval(TypedDict):
    state: Literal["approved"]
    source_path: str
    content_sha256: str
    selected_scope: str | list[str]
    approved_by: Nonblank
    evidence_ref: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class UpstreamTask(TypedDict):
    path: str
    snapshot: str
    content_hash: str
    blocked_by: list[str]
    depends_on: list[str]
    acceptance_ids: list[str]
    contributes_to_acceptance_ids: list[str]
    local_acceptance_criteria: list[Criterion]
    outcome: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class SourceFields(TypedDict, total=False):
    decomposition_run: str
    semantic_gap: Nonblank
    no_plan_ref: Nonblank
    delegated_planning_ref: Nonblank
    upstream_tasks: dict[str, UpstreamTask]
    text: str
    path: str
    selected_scope: str | list[str]
    acceptance: Required[Annotated[list[Criterion], Field(min_length=1)]]
    external_approval: ExternalApproval
    approval_evidence: Literal["canonical_plan_metadata", "explicit_external_hash_approval"]
    acceptance_origin: str
    parent_plan_ref: str
    directive: str
    selected_acceptance_ids: list[str]
    plan_id: str
    plan_revision: int
    plan_state: str
    approved_revision: int
    source: str


SourceKind = Literal["direct", "local_task", "factory_decompose_task", "approved_plan"]
ExecutionMode = Literal["single_task", "approved_plan"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Source(SourceFields, total=False):
    kind: str
    execution_mode: str
    snapshot: str
    content_hash: str
    hash: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class LockedSource(SourceFields):
    kind: SourceKind
    execution_mode: ExecutionMode
    snapshot: str
    content_hash: Nonblank
    hash: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class Agent(TypedDict):
    role: str
    profile: str
    specialization: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class NodeMaterials(TypedDict, total=False):
    owns: list[str]
    resources: list[str]
    read: list[str]
    handoff_inputs: list[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ContextNode(NodeMaterials, total=False):
    stage: Stage
    id: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class Node(NodeMaterials):
    id: Nonblank
    task: Nonblank
    stage: Stage
    agent: str | None
    depends_on: list[str]
    required_check_ids: NotRequired[list[str]]
    diagnosis_for: NotRequired[ReportRef]
    diagnostic_probe_for: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class GraphTopology(TypedDict):
    after_archive: NotRequired[Annotated[Literal["teacher"], Field(default="teacher")]]
    agents: dict[str, Agent]
    tasks: dict[str, Task]
    nodes: list[Node]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class Graph(GraphTopology):
    sources: dict[str, Source]


@with_config(ConfigDict(strict=True, extra="forbid"))
class LockedGraph(GraphTopology):
    sources: dict[str, LockedSource]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckApprovalPolicy(TypedDict):
    action: Nonblank
    path_regex: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class FinishRequirements(TypedDict):
    approval_policies: NotRequired[dict[CheckId, CheckApprovalPolicy]]
    allowed_checks: list[CheckSpec]
    required_checks: list[CheckSpec]
    gates: list[BoundaryGate]
    evidence_kinds: list[str]
    not_applicable_allowed: list[str]
    require_test_receipt: bool
    require_approval: bool
    require_writes_ready: bool
    require_evidence: bool


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class Assignment(TypedDict):
    task: Task
    source: LockedSource
    node: Node
    requirements: FinishRequirements
    agent: Agent
    policy_hash: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class EscalationPolicy(TypedDict):
    to: str
    after_failed_attempts: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class Capabilities(TypedDict):
    read: bool
    edit: bool
    commands: bool
    web: bool


WorkerRunner = Literal["native", "acpx", "pydantic"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ModelLimits(TypedDict, total=False):
    """Optional per-assignment limits for subscription models."""

    max_plan_tokens: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class AdapterRoute(TypedDict):
    harness: Alias
    runner: WorkerRunner
    connection: NotRequired[Alias]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Adapter(AdapterRoute):
    instructions: Nonblank
    worker_instructions: Nonblank


ProfileEnforcement = Literal["instructions", "required"]
MCPTool = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*\.[A-Za-z0-9_-]+$")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProfilePolicy(TypedDict):
    capabilities: Capabilities
    enforcement: ProfileEnforcement
    mcp: list[MCPTool]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProfileCommon(ProfilePolicy):
    role: Nonblank
    contract: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProfileChoice(TypedDict):
    model: Alias
    escalation: NotRequired[EscalationPolicy | None]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Profile(ProfileCommon, ProfileChoice):
    adapter: Alias
    worker_instructions: NotRequired[Nonblank]
    harness: NotRequired[Alias]
    runner: NotRequired[WorkerRunner]
    connection: NotRequired[Alias]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Model(TypedDict):
    id: Nonblank | None
    effort: NotRequired[Nonblank]
    limits: NotRequired[ModelLimits]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewBudgets(TypedDict):
    feature: Budget
    other: Budget


@with_config(ConfigDict(strict=True, extra="forbid"))
class RecoveryAllowance(TypedDict):
    recovery: Budget


@with_config(ConfigDict(strict=True, extra="forbid"))
class HistoricalRetryBudgets(RecoveryAllowance):
    static: Budget
    tests: Budget
    docs: Budget
    review: ReviewBudgets


@with_config(ConfigDict(strict=True, extra="forbid"))
class ContainerExecution(TypedDict):
    image: Nonblank
    credential_env: NotRequired[list[Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$")]]]
    codex_auth_file_env: NotRequired[Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$")]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ExecutionOptions(TypedDict):
    workspace: NotRequired[Literal["shared", "worktree", "container"]]
    max_parallel_runs: NotRequired[Positive]
    answer_timeout: NotRequired[Positive]
    container: NotRequired[ContainerExecution]
    on_budget_exhausted: Literal["human"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ExecutionPolicy(ExecutionOptions):
    max_repairs: Budget
    retry_budgets: RecoveryAllowance


@with_config(ConfigDict(strict=True, extra="forbid"))
class HistoricalExecutionPolicy(ExecutionOptions):
    retry_budgets: HistoricalRetryBudgets


@with_config(ConfigDict(strict=True, extra="forbid"))
class Connection(TypedDict):
    command: Nonblank
    args: NotRequired[list[Nonblank]]
    continuing_session: NotRequired[bool]
    usage_basis: NotRequired[Literal["opencode-acp-usage-v1"]]
    max_parallel_agents: Positive
    permissions: NotRequired[Literal["approve-reads", "approve-all", "deny-all"]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Acpx(TypedDict):
    command: Nonblank
    connections: dict[Alias, Connection]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Native(TypedDict):
    max_parallel_agents: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class Routing(TypedDict):
    defaults: dict[str, str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Orchestrator(TypedDict):
    model: Alias


@with_config(ConfigDict(strict=True, extra="forbid"))
class SelfImprovementProfiles(TypedDict, total=False):
    retro: Alias
    selection_judge: Alias


ReviewLaunch = Literal["auto", "manual", "disabled"]
ReviewMode = Literal["auto", "low", "medium", "high"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ImplementSettings(TypedDict, total=False):
    review_launch: ReviewLaunch
    pilot_bundle_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewGrouping(TypedDict):
    max_changed_lines: Positive
    max_files_per_group: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewGroupingSource(TypedDict):
    values: Nonblank
    without_section: list[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewSettings(TypedDict, total=False):
    mode: ReviewMode
    grouping: ReviewGrouping


@with_config(ConfigDict(strict=True, extra="forbid"))
class FinalReview(TypedDict):
    base_sha: Nonblank | None
    policy_base_sha: NotRequired[Nonblank]
    launch: ReviewLaunch
    mode: ReviewMode
    grouping: NotRequired[ReviewGrouping]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewBinding(TypedDict):
    key: Nonblank
    snapshot_id: Nonblank
    obligations: Nonblank
    intake_receipts: NotRequired[dict[str, dict[str, str]]]
    review_id: NotRequired[Nonblank]
    report: NotRequired[ReviewReportRef]
    previous_report: NotRequired[ReviewReportRef]


@with_config(ConfigDict(strict=True, extra="forbid"))
class DirectorySource(TypedDict):
    kind: Literal["local"]
    path: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class GitSource(TypedDict):
    kind: Literal["git"]
    repository: Nonblank
    revision: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]


InstalledSource = Annotated[DirectorySource | GitSource, Field(discriminator="kind")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Settings(TypedDict):
    self_improvement: NotRequired[SelfImprovementProfiles]
    implement: NotRequired[ImplementSettings]
    review: NotRequired[ReviewSettings]
    router: Nonblank
    orchestration: Nonblank
    orchestrator: NotRequired[Orchestrator]
    native: Native
    acpx: NotRequired[Acpx]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class Config(Settings):
    adapters: Annotated[dict[Alias, Adapter], Field(min_length=1)]
    # Saved snapshots retain the execution policy they were created with.
    execution: ExecutionPolicy | HistoricalExecutionPolicy
    # Source-only and installed runs retain their own configuration provenance.
    project: NotRequired[Nonblank]
    source: NotRequired[InstalledSource]
    _engine: NotRequired[str]
    _settings_without_model_values: NotRequired[str]
    _absent_project_documents: NotRequired[list[str]]
    models: Annotated[dict[Alias, Model], Field(min_length=1)]
    profiles: dict[Alias, Profile]
    routing: Routing
    _path: str
    _review_config_without_grouping: NotRequired[ReviewGroupingSource]
    _files: dict[str, str]
    _limits: dict[str, int]
    _roles: dict[str, list[str]]
    _defaults: dict[str, str]
    # Declarative project data is composed and validated by the profile boundary.
    _project: Policy
    _project_documents: NotRequired[dict[str, str]]
    _documents: dict[str, str]
    _binary_dependencies: NotRequired[list[str]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewPass(TypedDict):
    id: Nonblank
    result: Literal["PASS"]
    evidence: Nonblank
    reason: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewNotApplicable(TypedDict):
    id: Nonblank
    result: Literal["NOT_APPLICABLE"]
    evidence: Nonblank
    reason: Nonblank


ReviewCheck = Annotated[ReviewPass | ReviewNotApplicable, Field(discriminator="result")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ApprovalRequest(TypedDict):
    action: Nonblank
    execution_id: Nonblank
    evidence: Nonblank
    files: Annotated[
        dict[Nonblank, Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]],
        Field(min_length=1),
    ]
    revision: NotRequired[int]
    added_preimages: NotRequired[dict[str, str]]
    id: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class UnsuccessfulAttempt(TypedDict):
    attempted_work: Nonblank
    unmet_requirement: Nonblank
    evidence: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class Finding(TypedDict):
    id: Nonblank
    status: Literal["open", "ready", "fixed", "dismissed"]
    blocking: NotRequired[bool]
    owner_role: NotRequired[Nonblank]
    owner_node_id: NotRequired[Nonblank]
    task_id: NotRequired[Nonblank]
    summary: NotRequired[Nonblank]
    evidence: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class FindingUpdate(TypedDict):
    id: Annotated[str, StringConstraints(pattern=r"^REV-\d+$")]
    status: Literal["ready"]
    evidence: Nonblank
    task_id: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class FindingEvent(TypedDict):
    status: Literal["open", "ready", "fixed", "dismissed"]
    evidence: Nonblank
    node_id: Nonblank
    agent: Nonblank
    dispatch_id: Nonblank
    at: float
    revision: Positive
    files: dict[str, str]
    source_hash: Nonblank
    review_task_id: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class FindingView(TypedDict):
    id: Nonblank
    status: Literal["open", "ready", "fixed", "dismissed"]
    blocking: bool
    owner_role: Literal["implementer", "doc-writer"]
    owner_node_id: Nonblank
    task_id: NotRequired[Nonblank]
    summary: Nonblank
    evidence: Nonblank
    reviewed: NotRequired[FindingEvent]


@with_config(ConfigDict(strict=True, extra="forbid"))
class FindingRecord(FindingView):
    history: list[FindingEvent]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportRef(TypedDict):
    run_id: str
    node_id: str
    dispatch_id: str
    path: str
    sha256: str
    content_identity: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class AppliedCase(TypedDict):
    report_ref: ReportRef
    result: Nonblank


LessonId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=96)]
LessonScope = Literal["factory", "project"]


class CardChange(BaseModel):
    id: LessonId
    scope: LessonScope
    action: Literal["created", "updated", "deleted"]
    revision: str
    incident: str
    at: str
    confirmed: bool = False


@with_config(ConfigDict(strict=True, extra="forbid"))
class AppliedLesson(TypedDict):
    id: LessonId
    revision: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    result: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class WriteOffer(TypedDict, total=False):
    code: list[Nonblank]
    tests: list[Nonblank]
    docs: list[Nonblank]
    docs_current: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class WriteProof(TypedDict):
    offer: WriteOffer
    files: dict[str, str]
    basis: dict[str, str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class WriteDelivery(TypedDict):
    steps: NotRequired[dict[str, str]]
    request_id: Nonblank
    proof: WriteProof


RoleMaterialKind = Literal[
    "reproduction",
    "observation",
    "request-check",
    "cause",
    "documents",
    "document-review",
    "analysis",
]


@with_config(ConfigDict(strict=True, extra="forbid"))
class RoleMaterial(TypedDict):
    kind: RoleMaterialKind
    observation: Nonblank
    paths: list[Nonblank]
    checks: NotRequired[list[CheckId]]
    receipts: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class RoleRecord(TypedDict):
    request_id: Nonblank
    material: RoleMaterial
    files: dict[str, str]
    links: dict[str, str]
    verification_node: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CriterionAssessment(TypedDict):
    conclusion: Nonblank
    receipts: list[Nonblank]
    requested_checks: NotRequired[list[CheckId]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class VerifierAssessment(TypedDict):
    source: Nonblank
    status: Literal[
        "confirmed",
        "defect",
        "missing",
        "not_applicable",
        "owner_observed",
        "risk_accepted",
        "waived",
    ]
    observation: Nonblank
    evidence: list[Nonblank]
    owner_decision_reuse: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class VerifierOwnerAnswer(TypedDict):
    status: Literal["owner_observed", "risk_accepted", "waived"]
    question: Nonblank
    response: Nonblank
    reference: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class VerifierOwnerRecord(TypedDict):
    answer: VerifierOwnerAnswer
    dispatch_id: Nonblank
    candidate: Nonblank
    obligation: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportEvidence(TypedDict, total=False):
    coverage_notes: list[Nonblank]
    role_material: list[RoleMaterial]
    criterion_assessments: dict[Nonblank, CriterionAssessment]
    verifier_assessments: dict[Nonblank, VerifierAssessment]
    write_result: WriteOffer
    applied_lessons: list[AppliedLesson]
    applied_cases: list[AppliedCase]
    review_checks: list[ReviewCheck]
    not_applicable: dict[str, str]
    verdict: Literal["APPROVE", "NEEDS_WORK", "RETHINK", "BLOCKED_TOOL_ERROR"]
    observed_source_drift: bool
    approval_request: ApprovalRequest
    gate_results: list[GateResult]
    findings: list[Finding]
    finding_updates: list[FindingUpdate]
    evidence: str
    verification: list[Verification]
    unsuccessful_attempt: UnsuccessfulAttempt


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportCore(ReportEvidence):
    run_id: Nonblank
    dispatch_id: Nonblank
    node_id: Nonblank
    source_hash: Nonblank
    terminal: Terminal
    outcome: Literal["PASS", "FAIL", "BLOCKED"]
    summary: Nonblank
    stage_result: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class ReportDraft(ReportCore):
    task_id: NotRequired[Nonblank]
    slice_id: NotRequired[Nonblank]
    checks: NotRequired[list[CheckResult]]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class ReportSummary(ReportCore):
    task_id: Nonblank
    slice_id: Nonblank
    checks: list[CheckResult]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class Report(ReportSummary):
    files: dict[str, str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PacketRef(TypedDict):
    run_id: str
    node_id: str
    dispatch_id: str
    source_hash: str
    path: str
    sha256: str
    revision: str


type DispatchStatus = Literal["pending", "reserved", "running", "unknown", "done", "blocked"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PilotReportBinding(TypedDict):
    operation_key: Nonblank
    handle: Nonblank
    generation: int


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportSubmission(TypedDict):
    request_id: str
    report_id: str
    pilot_prompt: NotRequired[PilotReportBinding]


@with_config(ConfigDict(strict=True, extra="forbid"))
class EngineVerification(TypedDict):
    outcome: Literal["PASS", "FAIL", "BLOCKED"]
    receipts: dict[str, str]
    blockers: dict[str, str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class RepairIntent(TypedDict):
    task_id: Nonblank
    author_dispatch_id: Nonblank
    evidence_node: Nonblank
    evidence_dispatch_id: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class Dispatch(TypedDict, total=False):
    repair: RepairIntent
    document_baseline: dict[str, str]
    initial_owned_files: dict[str, str]
    role_records: list[RoleRecord]
    write_deliveries: list[WriteDelivery]
    terminal_input: Nonblank
    engine_verification: EngineVerification
    engine_approval: ApprovalRequest
    status: Required[DispatchStatus]
    attempt: Required[Budget]
    dispatch_id: str
    pool: str
    profile: str
    role: str
    handle: str
    model: str
    report: Report
    assignment: Assignment
    report_ref: ReportRef
    submission: ReportSubmission
    prompt: dict[str, str]
    packet_file: PacketRef
    packet_receipt: str
    confirmed_packet_sha256: str
    acpx_session_sha256: str
    prompt_submitted: bool
    prompt_hash: str
    gate_result: GateResult
    project_gate_results: list[GateResult]
    observed: str
    terminal_evidence: str
    reason: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class CompositeStage(TypedDict):
    execution_id: str
    spec: ExecutableCheck
    output: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProcessOwner(TypedDict):
    execution_id: Nonblank
    process_group: Positive
    platform: Literal["posix", "nt"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class StageFacts(TypedDict):
    output_hash: NotRequired[str]
    input_scope: list[str]
    files: dict[str, str]
    after_files: dict[str, str]
    exit_code: int | None
    error: str | None
    mode: NotRequired[Literal["full", "filtered", "update"] | None]
    selection: NotRequired[TestSelection | None]
    verification: NotRequired[list[Verification]]
    reported_runtime: NotRequired[ReportedCheckRuntime]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProcessFacts(TypedDict):
    execution_id: Nonblank
    process_group: Positive
    stages: dict[str, StageFacts]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ExecutionReceipt(TypedDict, total=False):
    run_id: Required[str]
    node_id: Required[str]
    dispatch_id: Required[str]
    source_hash: Required[str]
    spec: Required[ExecutableCheck]
    input_scope: Required[list[str]]
    files: Required[dict[str, str]]
    status: Required[str]
    started_at: Required[float]
    engine_grant: str
    runner_pid: int
    owner: ProcessOwner
    process_facts: ProcessFacts
    request_id: Required[str]
    composite_stages: list[CompositeStage]
    composite_parent: str
    mode: str
    selection: TestSelection
    verification: list[Verification]
    output_before: dict[str, str]
    output_after: dict[str, str]
    pid: int
    output: Required[str]
    environment: Required[dict[str, str | None]]
    ended_at: float
    error: str | None
    after_files: dict[str, str]
    output_hash: str
    result: CommandResult


@with_config(ConfigDict(strict=True, extra="forbid"))
class TestRetry(TypedDict):
    """Recorded retry provenance retained even when the active retry graph changes."""

    node: Nonblank
    attempt: Positive
    failed_dispatch: Nonblank
    diagnosis_dispatch: Nonblank
    repair_node: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class RetroNote(TypedDict):
    source: Nonblank
    observation: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class DeliveryVolume(TypedDict):
    """One confirmed transfer. Units describe the transport, not model reads."""

    bytes: Positive
    delivery_bytes: Positive
    chunks: Positive
    retained_instruction_bytes: Budget


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class LedgerEvent(TypedDict):
    approval: NotRequired[ApprovalRequest]
    owned_changes: NotRequired[dict[Nonblank, Nonblank]]
    repair: NotRequired[RepairIntent]
    route: NotRequired[list[str]]
    lesson_retro: NotRequired[RetroNote]
    lesson_incident: NotRequired[str]
    lesson_checkout: NotRequired[str | None]
    lesson_user: NotRequired[str]
    lesson_reports: NotRequired[list[ReportRef]]
    lesson_accepted_reports: NotRequired[dict[str, ReportRef]]
    lesson_applications: NotRequired[list[AppliedLesson]]
    lesson_applied_cases: NotRequired[list[AppliedCase]]
    at: float
    event: Nonblank
    node: NotRequired[Nonblank]
    task: NotRequired[Nonblank]
    dispatch_id: NotRequired[Nonblank]
    execution_id: NotRequired[Nonblank]
    delivery: NotRequired[DeliveryVolume]
    result: NotRequired[str]
    outcome: NotRequired[Literal["PASS", "FAIL", "BLOCKED"]]
    sha256: NotRequired[str]
    reason: NotRequired[str]
    handle: NotRequired[str]
    model: NotRequired[str]
    status: NotRequired[str]
    evidence: NotRequired[str]
    terminal_evidence: NotRequired[str]
    previous: NotRequired[Dispatch | Session | EscalationStop | None]
    previous_graph: NotRequired[LockedGraph]
    previous_nodes: NotRequired[dict[str, Dispatch]]
    previous_config: NotRequired[Config]
    authorization: NotRequired[str]
    role: NotRequired[str]
    harness: NotRequired[str | None]
    agent: NotRequired[str]
    handoff: NotRequired[str]
    task_handoffs: NotRequired[dict[str, Nonblank]]
    stage: NotRequired[str]
    decision: NotRequired[str]
    target: NotRequired[str]
    retry_cause: NotRequired[str]
    test_retry: NotRequired[TestRetry]
    request_id: NotRequired[str]
    verifier_owner: NotRequired[dict[str, VerifierOwnerRecord]]
    added_scope: NotRequired[list[str]]
    session: NotRequired[str]
    operation: NotRequired[str]
    operation_key: NotRequired[str]
    generation: NotRequired[int]
    usage: NotRequired[list[dict[str, object]]]
    pydantic_requests: NotRequired[list[dict[str, object]]]
    managed_acpx_usage: NotRequired[dict[str, object]]
    review_revision: NotRequired[Annotated[int, Field(gt=0)]]
    review_state_id: NotRequired[Nonblank]
    review_origin_id: NotRequired[Nonblank]
    review_report: NotRequired[ReviewReportRef]
    review_snapshot_id: NotRequired[str]
    review_obligations: NotRequired[str]
    connection: NotRequired[str]
    effort: NotRequired[str]
    argv: NotRequired[list[str]]
    effort_argv: NotRequired[list[str]]
    exit_code: NotRequired[int]
    stdout: NotRequired[str]
    stderr: NotRequired[str]
    recovered_stdout: NotRequired[str]
    recovered_stderr: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CorrectionSummary(TypedDict):
    identity: Annotated[list[Nonblank], Field(min_length=4, max_length=4)]
    source_hash: Nonblank
    from_profile: Nonblank
    kind: Literal["quality", "environment", "requirements"]
    cause: Literal["static", "tests", "docs", "review"]
    reason: Nonblank
    handoff: Nonblank
    evidence: NotRequired[ReportSummary]
    report_ref: NotRequired[ReportRef]
    review_report_ref: NotRequired[ReviewReportRef]
    check_receipts: NotRequired[list[Nonblank]]
    diagnosis_report_ref: NotRequired[ReportRef]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class CorrectionRecord(CorrectionSummary):
    baseline_repair: NotRequired[bool]
    inherited_writes: NotRequired[dict[Nonblank, Nonblank]]
    request_hash: Nonblank
    task_id: Nonblank
    node_id: Nonblank
    to_profile: Nonblank
    terminal_evidence: Nonblank
    failure_count: Budget
    decision: Literal["blocked", "human", "retry", "escalate"]
    at: float
    budget_cause: Literal["static", "tests", "docs", "review", "recovery", "repair"]
    budget_remaining: int
    reassigned_nodes: NotRequired[list[Nonblank]]
    agents: NotRequired[dict[str, str]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class EscalationStop(TypedDict):
    terminal_evidence: NotRequired[Nonblank]
    reason: Nonblank
    decision: Literal["blocked", "human"]
    node_id: Nonblank
    node_ids: NotRequired[list[Nonblank]]
    kind: Literal["quality", "environment", "requirements", "source_reintake"]
    cause: Literal["static", "tests", "docs", "review", "recovery"]
    budget_exhausted: bool
    authorization: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Session(TypedDict):
    handle: Nonblank
    model: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class IsolatedQuestion(TypedDict):
    id: str
    text: str
    purpose: NotRequired[Literal["choice", "final-failure"]]
    opened_at: NotRequired[float]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PilotQuestion(TypedDict):
    id: str
    worker_request_id: NotRequired[Nonblank]
    node_id: str
    task_id: NotRequired[str]
    dispatch_id: str
    agent_id: str
    epoch: int
    handle: NotRequired[str]
    waiting_generation: NotRequired[str]
    text: str
    opened_at: NotRequired[float]
    final_failure: bool
    delivery: Literal["open", "saved", "unknown", "accepted", "closed"]
    command_id: NotRequired[str]
    answer: NotRequired[str]
    authorize_failure: NotRequired[bool]
    receipt_hash: NotRequired[str]
    receipt_path: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class State(TypedDict):
    pilot_questions: NotRequired[dict[str, PilotQuestion]]
    route_holds: NotRequired[dict[str, str]]
    final_review: NotRequired[FinalReview]
    improvement_start: NotRequired[ImprovementStart]
    review_bindings: NotRequired[dict[str, ReviewBinding]]
    verifier_owner: NotRequired[dict[str, dict[str, VerifierOwnerRecord]]]
    definitions: dict[str, Nonblank]
    contract_baseline: dict[str, str]
    lesson_run_checkout: str | None
    final_teacher_event: NotRequired[str]
    teacher_seed_id: NotRequired[str]
    origin: Literal["direct", "managed"]
    run_id: str
    pilot_bundle_sha256: NotRequired[str]
    managed_intake_sha256: NotRequired[str]
    revision: Positive
    status: Literal["active", "completed", "cancelled"]
    workspace: Nonblank
    graph: LockedGraph
    config: Config
    nodes: dict[str, Dispatch]
    counters: dict[str, int]
    executions: NotRequired[dict[str, ExecutionReceipt]]
    sessions: dict[str, Session]
    transport_artifacts: NotRequired[list[str]]
    packet_hashes: NotRequired[dict[str, str]]
    archive_path: NotRequired[str]
    acp_created: NotRequired[dict[str, str]]
    epochs: NotRequired[dict[str, int]]
    retired_handles: NotRequired[list[str]]
    handle_owners: dict[str, str]
    events: list[LedgerEvent]
    corrections: NotRequired[list[CorrectionRecord]]
    review_findings: NotRequired[dict[str, dict[str, FindingRecord]]]
    escalation_stops: NotRequired[dict[str, EscalationStop]]
    retired_node_profiles: NotRequired[dict[str, list[str]]]
    summary: NotRequired[str]
    report_hashes: NotRequired[dict[str, str]]
    report_index: NotRequired[dict[str, ReportRef]]
    pause_reason: NotRequired[str]
    isolated_accepted_sha: NotRequired[str]
    isolated_failure: NotRequired[str]
    isolated_failure_authority: NotRequired[str]
    isolated_failure_authorizations: NotRequired[list[str]]
    isolated_question: NotRequired[IsolatedQuestion]
    isolated_answers: NotRequired[dict[str, str]]
    isolated_workers: NotRequired[bool]
    parallel_worktree: NotRequired[bool]
    processed_results: NotRequired[list[str]]


def agent_key(node: Node) -> str:
    agent = node["agent"]
    if agent is None:
        raise ValueError("Worker node requires an agent")
    return agent


def runtime_fingerprint(state: State) -> str | None:
    return state.get("managed_intake_sha256") or state.get("pilot_bundle_sha256")


def active_commands(state: State) -> dict[str, ExecutionReceipt]:
    return {
        key: record
        for key, record in state.get("executions", {}).items()
        if record["status"] == "RUNNING"
    }
