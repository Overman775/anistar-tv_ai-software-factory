"""Closed wire records for a mutation batch and its physical executions."""

from typing import Annotated, Literal

from pydantic import Field

from factory.processes.records import Record
from factory.project.contracts import Hash, Nonblank
from factory.review.check_receipt_contract import CheckSelection, ReportedStage
from factory.review.decisions import Unresolved
from factory.review.protocol.shapes import Evidence
from factory.runtime.observability.usage import Measurement

type TestLevel = Literal["unit", "integration", "e2e"]
type Risk = Literal["critical", "high", "medium", "low"]
type Scope = Literal["affected", "preexisting"]
type CommandStatus = Literal["PASS", "FAIL", "BLOCKED"]
type Duration = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class CommandRef(Record):
    tool_id: Nonblank
    stage_id: Nonblank


class MutationTest(CommandRef):
    test: Nonblank
    assertion: Nonblank
    level: TestLevel


class MutationScenario(Record):
    id: Nonblank
    finding_id: Nonblank
    requirement_id: Nonblank
    expectation_source: Nonblank
    expected: Nonblank
    trigger: Nonblank
    fault: Nonblank
    activation: CommandRef
    activated: Nonblank
    paths: Annotated[list[Nonblank], Field(min_length=1)]
    tests: Annotated[list[MutationTest], Field(min_length=1)]
    required_level: TestLevel | None = None
    required: bool = True
    risk: Risk = "medium"
    scope: Scope = "affected"


class AuthorRequirements(Record):
    profile: Nonblank
    instructions: Nonblank
    context: Nonblank


class SessionBinding(AuthorRequirements):
    handle: Nonblank
    snapshot_id: Hash
    role: Nonblank
    busy: bool = False


class DirectEvidence(Record):
    tool_id: Nonblank
    stage_id: Nonblank
    test: Nonblank
    exact_assertion: Nonblank
    expected: Nonblank
    expectation_source: Nonblank
    exercises_target: bool
    independent_expectation: bool
    mocked_target: bool


class Disposition(Record):
    kind: Literal["direct", "coverage_gap", "alternative", "rewrite"]
    reason: Nonblank
    evidence: DirectEvidence | None = None
    primary_evidence: list[Evidence] = Field(default_factory=list)


class ScenarioDecision(Record):
    answer: object | None = None
    unresolved: Unresolved | None = None
    disposition: Disposition | None = None


class Preparation(Record):
    snapshot_id: Hash
    scenarios: list[MutationScenario]
    decisions: dict[str, ScenarioDecision]
    author: SessionBinding | None = None


class Patch(Record):
    diff: Nonblank
    sha256: Hash
    paths: Annotated[list[Nonblank], Field(min_length=1)]


class Bind(Record):
    action: Literal["bind"]
    dispatch: Nonblank
    session: SessionBinding


class Patches(Record):
    action: Literal["patches"]
    dispatch: Nonblank
    handle: Nonblank
    patches: dict[str, Patch]
    missing: dict[str, Nonblank] = Field(default_factory=dict)
    usage: Measurement | None = None
    duration_ms: Duration | None = None


class AuthorRecovery(Record):
    action: Literal["author-lost", "author-stopped"]
    dispatch: Nonblank
    reason: Nonblank


class ReviewConclusion(Record):
    outcome: Literal["sufficient", "defect", "open"]
    reason: Nonblank
    attempt_ids: list[Hash]


class Review(Record):
    action: Literal["review"]
    handle: Nonblank
    conclusions: dict[str, ReviewConclusion]


class Claim(Record):
    action: Literal["claim"]
    scenario_id: Nonblank
    request: Nonblank
    repeat_reason: Nonblank | None = None


class Missing(Record):
    action: Literal["missing", "stopped"]
    scenario_id: Nonblank
    attempt_id: Hash
    reason: Nonblank


class Activation(Record):
    scenario_id: Nonblank
    observed: Nonblank


class Assertion(Record):
    scenario_id: Nonblank
    test: Nonblank
    assertion: Nonblank
    expected: Nonblank
    observed: Nonblank


class CommandReceipt(CommandRef):
    execution_id: Hash
    argv: list[Nonblank]
    cwd: Nonblank
    timeout_seconds: Annotated[int, Field(gt=0)]
    duration_ms: Duration
    status: CommandStatus
    exit_code: int | None
    error: str | None = None
    selection: CheckSelection | None = None
    observations: list[ReportedStage] = Field(default_factory=list)
    activation: Activation | None = None
    target_failures: list[Assertion] = Field(default_factory=list)
    stdout_sha256: Hash
    stderr_sha256: Hash
    stdout_excerpt: str
    stderr_excerpt: str


class MutationReceipt(Record):
    review_id: Nonblank
    snapshot_id: Hash
    batch_id: Hash
    finding_id: Nonblank
    scenario_id: Nonblank
    attempt_id: Hash
    patch_sha256: Hash
    applied_patch_sha256: Hash | None
    base_content: Hash | None
    conditions_sha256: Hash
    baseline: list[CommandReceipt]
    mutant: list[CommandReceipt]
    duration_ms: Duration
    error: Nonblank | None = None


class Result(Record):
    action: Literal["result"]
    result: MutationReceipt
