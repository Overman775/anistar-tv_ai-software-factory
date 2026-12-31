"""Wire records shared by standalone Review producers and consumers."""

from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, StringConstraints, with_config
from typing_extensions import TypedDict

from factory.checks.command import Argument, CommandExecution, CommandKind
from factory.decisions.decision_contract import Estimate
from factory.gates.gate_contract import GateResult
from factory.project.contracts import Hash, Nonblank, ProjectCommand, Snapshot
from factory.review.check_receipt_contract import CheckStageResult

GitHash = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Lens = Literal["system-design", "runtime-safety", "verification-quality"]
Severity = Literal["critical", "high", "medium"]
Positive = Annotated[int, Field(gt=0)]
Index = Annotated[int, Field(ge=0)]
LocalFileMode = Literal["100644", "100755", "120000"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Identity(TypedDict):
    schema_version: Literal["5"]
    review_id: Nonblank
    mode: Literal["branch", "pr", "feature", "local"]
    base_sha: GitHash | None
    head_sha: GitHash
    scope_hash: Hash
    snapshot_id: Hash


@with_config(ConfigDict(strict=True, extra="forbid"))
class SourceSnapshot(TypedDict):
    id: Nonblank
    locator: Nonblank
    content: Nonblank
    captured_at: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class Requirement(TypedDict):
    id: Nonblank
    source_id: Nonblank
    text: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class PrSnapshot(TypedDict):
    url: Nonblank
    title: str
    body: str
    captured_at: Nonblank
    head_sha: GitHash


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewContext(TypedDict):
    sources: list[SourceSnapshot]
    requirements: list[Requirement]
    limitations: list[Nonblank]
    pr: PrSnapshot | None


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewCommand(TypedDict):
    argv: Annotated[list[Argument], Field(min_length=1)]
    cwd: NotRequired[Argument]
    timeout_seconds: NotRequired[Annotated[int, Field(ge=1, le=86400)]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PlannedExecution(ReviewCommand):
    inputs: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class AdditionalCheck(TypedDict):
    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
    method: Nonblank
    execution: PlannedExecution | CommandExecution
    kind: NotRequired[CommandKind]
    after: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PlannedCheck(TypedDict):
    id: Nonblank
    method: Nonblank
    execution: CommandExecution
    kind: NotRequired[CommandKind]
    after: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Assignment(TypedDict):
    id: Lens
    name: Nonblank
    role: Literal["reviewer"]
    profile: Nonblank
    criteria: list[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PinnedSource(TypedDict):
    content: str
    sha256: Hash


@with_config(ConfigDict(strict=True, extra="forbid"))
class LocalFile(TypedDict):
    mode: LocalFileMode
    sha256: Hash


@with_config(ConfigDict(strict=True, extra="forbid"))
class ImprovementStart(TypedDict):
    """Exact files sealed by the parent before the shared child starts."""

    parent: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
    source_sha256: Hash
    files: dict[Nonblank, LocalFile | None]


@with_config(ConfigDict(strict=True, extra="forbid"))
class LocalFileSides(TypedDict):
    old: LocalFile | None
    new: LocalFile | None


@with_config(ConfigDict(strict=True, extra="forbid"))
class FilterMatch(TypedDict):
    layer: Literal["factory", "project"]
    list_name: str
    pattern: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class SideSelection(TypedDict):
    role: Literal["main", "test", "excluded"]
    reason: str
    matches: list[FilterMatch]
    secret: bool


@with_config(ConfigDict(strict=True, extra="forbid"))
class SelectedOperation(TypedDict):
    id: str
    kind: Literal["add", "delete", "modify", "rename", "feature"]
    role: Literal["main", "test", "excluded"]
    old: str | None
    new: str | None
    old_access: SideSelection | None
    new_access: SideSelection | None
    reason: str
    additions: int
    deletions: int


@with_config(ConfigDict(strict=True, extra="forbid"))
class LocalSnapshotBasis(TypedDict):
    workspace: Nonblank
    base_sha: GitHash
    head_sha: GitHash
    improvement_start: NotRequired[ImprovementStart]
    files: dict[str, LocalFileSides]
    diff_sha256: Hash


@with_config(ConfigDict(strict=True, extra="forbid"))
class LocalSnapshot(LocalSnapshotBasis):
    id: Hash
    diff_base64: str
    selection: NotRequired[list[SelectedOperation]]
    selection_error: NotRequired[Nonblank]
    observed: dict[str, LocalFile | None]
    entire_checkout: bool


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewReportRef(TypedDict):
    review_id: Nonblank
    version: Positive
    snapshot_id: Hash
    sha256: Hash


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class Manifest(Identity):
    target: Nonblank
    policy_base_sha: NotRequired[GitHash]
    implement_verified_checks: NotRequired[list[Nonblank]]
    candidate_checkout: NotRequired[Nonblank]
    scope_files: list[Nonblank]
    selection: NotRequired[list[SelectedOperation]]
    selection_error: NotRequired[Nonblank]
    diff_base64: NotRequired[str]
    candidate_sha256: NotRequired[Hash]
    diff_file: NotRequired[Nonblank | None]
    diff_sha256: NotRequired[Hash | None]
    source_sha256: NotRequired[dict[str, Hash] | None]
    local_snapshot: NotRequired[LocalSnapshot]
    policy_decisions: NotRequired[dict[str, Estimate]]
    command_applicability: NotRequired[dict[str, Literal["required", "excluded", "unresolved"]]]
    project_policy: Snapshot
    context: ReviewContext
    additional_checks: list[AdditionalCheck]
    checks: list[PlannedCheck | ProjectCommand]
    followup_checks: list[ProjectCommand]
    assignments: list[Assignment]
    core_criteria: list[Annotated[list[Nonblank], Field(min_length=3, max_length=3)]]
    command_selection_reason: Nonblank
    source_evidence: dict[str, PinnedSource]


@with_config(ConfigDict(strict=True, extra="forbid"))
class SourceEvidence(TypedDict):
    kind: Literal["source"]
    path: Nonblank
    line: Positive
    side: Literal["new", "old"]
    quote: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Inspection(TypedDict):
    kind: Literal["inspection"]
    path: Nonblank
    line: Positive
    side: NotRequired[Literal["new", "old"]]
    quote: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Binary(TypedDict):
    kind: Literal["binary"]
    path: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ModeChange(TypedDict):
    kind: Literal["file_operation"]
    path: Nonblank
    operation: Literal["mode"]
    old_mode: Nonblank
    new_mode: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class Rename(TypedDict):
    kind: Literal["file_operation"]
    path: Nonblank
    operation: Literal["rename"]
    old_path: Nonblank
    new_path: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class RequirementEvidence(TypedDict):
    kind: Literal["requirement"]
    requirement_id: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ToolEvidence(TypedDict):
    kind: Literal["tool"]
    tool_id: Nonblank
    command_index: Index


type Evidence = Annotated[
    SourceEvidence
    | Inspection
    | Binary
    | RequirementEvidence
    | ToolEvidence
    | Annotated[ModeChange | Rename, Field(discriminator="operation")],
    Field(discriminator="kind"),
]
EvidenceList = Annotated[list[Evidence], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class RuleReference(TypedDict):
    path: Nonblank
    side: Literal["old", "new"]
    layer: Literal["ocr", "factory", "project", "worker"]
    source: Nonblank
    text_sha256: Hash
    line: Positive
    quote: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class BehaviorEffect(TypedDict):
    description: Nonblank
    requirement_id: Nonblank
    evidence: EvidenceList


@with_config(ConfigDict(strict=True, extra="forbid"))
class Finding(TypedDict):
    finding_id: Nonblank
    gate_id: NotRequired[Nonblank | None]
    kind: NotRequired[Literal["missing-requirement"]]
    path: NotRequired[Nonblank | None]
    line: NotRequired[Positive | None]
    rule: Nonblank
    description: Nonblank
    fix: Nonblank
    severity: Severity
    confidence: Literal["high", "medium", "low"]
    evidence: Annotated[list[object], Field(min_length=1)]
    investigation: NotRequired[Nonblank]
    rule_reference: NotRequired[RuleReference]


@with_config(ConfigDict(strict=True, extra="forbid"))
class LensGate(TypedDict):
    gate_id: Nonblank
    status: Literal["PASS", "FINDING", "NOT_APPLICABLE", "NOT_RUN"]
    reason: NotRequired[Nonblank]
    evidence: NotRequired[list[object]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class LensResult(Identity):
    lens: Lens
    done_signal: Literal["COMPLETE"]
    gates: list[object]
    findings: list[object]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Dismissal(TypedDict):
    finding_id: Nonblank
    reason: Nonblank
    evidence: EvidenceList


@with_config(ConfigDict(strict=True, extra="forbid"))
class SeverityOverride(TypedDict):
    finding_id: Nonblank
    severity: Severity
    reason: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ManualMerge(TypedDict):
    source_ids: Annotated[list[Nonblank], Field(min_length=2)]
    reason: Nonblank
    finding: Finding


@with_config(ConfigDict(strict=True, extra="forbid"))
class FindingResolution(TypedDict):
    finding_id: Nonblank
    status: Literal["resolved", "open"]
    reason: Nonblank
    evidence: EvidenceList


@with_config(ConfigDict(strict=True, extra="forbid"))
class QA(Identity):
    code_verdict: Literal["APPROVE", "NEEDS_WORK", "RETHINK"]
    semantic_gap: NotRequired[str | None]
    notes: NotRequired[list[str]]
    added_findings: NotRequired[list[object]]
    dismissals: NotRequired[list[object]]
    severity_overrides: NotRequired[list[object]]
    manual_merges: NotRequired[list[object]]
    finding_resolutions: NotRequired[list[FindingResolution]]
    effects: NotRequired[list[BehaviorEffect]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CommandSummary(ReviewCommand):
    exit_code: int | None
    error: NotRequired[Nonblank | None]
    stdout_truncated: bool
    stderr_truncated: bool


@with_config(ConfigDict(strict=True, extra="forbid"))
class CommandResult(CommandSummary):
    stdout_path: NotRequired[Nonblank]
    stderr_path: NotRequired[Nonblank]
    stdout_excerpt: NotRequired[str]
    stderr_excerpt: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CompletedTool(Identity):
    tool_id: Nonblank
    status: Literal["PASS", "FAIL", "BLOCKED"]
    reason: NotRequired[None]
    commands: Annotated[list[CommandResult], Field(min_length=1)]
    attempt_id: NotRequired[Hash]
    plan_hash: NotRequired[Hash]
    input_hash: NotRequired[Hash]
    stages: NotRequired[list[CheckStageResult]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class SkippedTool(Identity):
    tool_id: Nonblank
    status: Literal["NOT_RUN", "NOT_APPLICABLE"]
    reason: Nonblank
    commands: NotRequired[Annotated[list[CommandResult], Field(max_length=0)] | None]


ToolResult = Annotated[CompletedTool | SkippedTool, Field(discriminator="status")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class NormalizedFinding(Finding):
    found_by: list[Nonblank]
    source_ids: list[Nonblank]
    qa_severity_reason: NotRequired[Nonblank]
    qa_merge_reason: NotRequired[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class DismissedFinding(TypedDict):
    finding: NormalizedFinding
    dismissed_by: Literal["qa"]
    reason: Nonblank
    evidence: EvidenceList


@with_config(ConfigDict(strict=True, extra="forbid"))
class FailingCommand(CommandSummary):
    tool_id: Nonblank
    command_index: Index


@with_config(ConfigDict(strict=True, extra="forbid"))
class GateCoverage(TypedDict):
    expected: list[Nonblank]
    reported: list[Nonblank]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProtocolResult(TypedDict):
    schema_version: Literal["5"] | None
    review_id: Nonblank | None
    mode: Literal["branch", "pr", "feature", "local"] | None
    base_sha: GitHash | None
    head_sha: GitHash | None
    scope_hash: Hash | None
    snapshot_id: NotRequired[Hash]
    candidate_files: NotRequired[dict[str, LocalFileSides]]
    pipeline_status: Literal["INCOMPLETE", "COMPLETE"]
    code_verdict: Literal["APPROVE", "NEEDS_WORK", "RETHINK"] | None
    semantic_gap: str | None
    findings: list[NormalizedFinding]
    dismissed_findings: list[DismissedFinding]
    tool_statuses: dict[
        str, Literal["MISSING", "PASS", "FAIL", "BLOCKED", "NOT_APPLICABLE", "NOT_RUN"]
    ]
    tool_failures: list[Nonblank]
    failing_commands: list[FailingCommand]
    gate_coverage: dict[Lens, GateCoverage]
    qa_notes: list[str]
    source_requirements: list[Requirement]
    context_limitations: list[Nonblank]
    errors: list[Nonblank]
    stop_reason: NotRequired[Literal["check_failed", "execution_unknown", "evidence_missing"]]
    next_action: NotRequired[
        Literal["repair_candidate", "diagnose_failure", "reconcile_check", "obtain_evidence"]
    ]
    gate_result: GateResult


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewSource(TypedDict):
    kind: Literal["review"]
    target: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewAssignmentTask(TypedDict):
    scope: Annotated[list[Nonblank], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReviewAssignment(Identity):
    dispatch: NotRequired[Nonblank]
    check_receipts: NotRequired[dict[str, ToolResult]]
    candidate_files: NotRequired[dict[str, LocalFileSides]]
    diff: NotRequired[str]
    profile: Nonblank
    name: Nonblank
    lens: Lens
    source: ReviewSource
    task: ReviewAssignmentTask
    project_policy: Snapshot
    manifest: Nonblank
    context: ReviewContext
    owned_gates: dict[Nonblank, Nonblank]
    parent_evidence: list[Nonblank]
