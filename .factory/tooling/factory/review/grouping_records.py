"""Strict inputs and saved records for grouped Review."""

from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from factory.runtime.contracts import Budget, Nonblank, Positive, ReviewGrouping
from factory.runtime.workflow_core import Invalid
from factory.validation import validation_message

type Side = Literal["old", "new"]
type Outcome = Literal["established", "refuted", "open"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class TestRead(TypedDict):
    operation: Positive
    side: Side
    start: NotRequired[Positive]
    end: NotRequired[Positive]
    limit: NotRequired[Positive]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Operation(TypedDict):
    id: Nonblank
    role: Literal["main", "test", "excluded"]
    kind: Literal["add", "delete", "modify", "rename", "feature"]
    old: str | None
    new: str | None
    additions: Budget
    deletions: Budget


@with_config(ConfigDict(strict=True, extra="forbid"))
class Lines(TypedDict):
    side: Side
    start: Positive
    end: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class Risk(TypedDict):
    first_step: Nonblank
    distinguishing_observation: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProposedGroup(TypedDict):
    operations: Annotated[list[Positive], Field(min_length=1)]
    question: Nonblank
    expected_evidence: Nonblank
    context: NotRequired[list[Positive]]
    risk: NotRequired[Risk]
    ranges: NotRequired[dict[str, list[Lines]]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProposedSeam(TypedDict):
    id: Nonblank
    question: Nonblank
    groups: Annotated[list[Positive], Field(min_length=1)]
    operation_dependencies: NotRequired[list[Positive]]
    consumer_query: NotRequired[Nonblank]
    expected_evidence: NotRequired[Nonblank]
    risk: NotRequired[Risk]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Proposal(TypedDict):
    groups: list[ProposedGroup]
    seams: NotRequired[list[ProposedSeam]]


class Group(TypedDict):
    id: str
    operations: list[int]
    question: str
    expected_evidence: str
    context: list[int]
    ranges: dict[str, list[Lines]]
    risk: Risk | None


class Seam(TypedDict):
    id: str
    question: str
    groups: list[str]
    dependencies: list[int]
    consumer_query: str | None
    expected_evidence: str | None
    risk: Risk | None


@with_config(ConfigDict(strict=True, extra="forbid"))
class GroupResult(TypedDict):
    snapshot_id: Nonblank
    group_id: Nonblank
    attempt: Nonblank
    status: Literal["complete", "partial"]
    reason: Nonblank
    evidence: list[Nonblank]
    inspected: NotRequired[list[Positive]]


class ReadReceipt(TypedDict):
    snapshot_id: str
    group_id: str
    operation: int
    path: str
    side: Side
    ranges: list[Lines]
    truncated: bool
    next_start: int | None
    sha256: str


class SearchReceipt(TypedDict):
    snapshot_id: str
    group_id: str
    pattern: str
    side: Side
    scope: Literal["group", "allowed"]
    paths: list[str]
    partial_path: str | None
    next_line: int | None
    status: Literal["complete", "truncated", "error"]
    matches: int
    sha256: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class NeededLines(Lines):
    operation: Positive


@with_config(ConfigDict(strict=True, extra="forbid"))
class Checkpoint(TypedDict):
    snapshot_id: Nonblank
    group_id: Nonblank
    question_id: Nonblank
    question: Nonblank
    outcome: Outcome
    reason: Nonblank
    evidence: list[Nonblank]
    next_check: NotRequired[Nonblank]
    required_ranges: NotRequired[list[NeededLines]]


class GroupCatalog(TypedDict):
    groups: list[Group]
    seams: dict[str, Seam]


class SavedGrouping(TypedDict):
    snapshot_id: str
    thresholds: ReviewGrouping
    operations: list[Operation]
    ranges: dict[str, list[Lines]]
    primary_count: int
    changed_lines: int
    required: bool
    proposal_sha256: str | None
    groups: list[Group]
    seams: dict[str, Seam]
    reads: dict[str, ReadReceipt]
    searches: dict[str, SearchReceipt]
    checkpoints: dict[str, Checkpoint]
    checkpoint_history: list[str]
    results: dict[str, GroupResult]
    recheck: bool
    catalog: NotRequired[GroupCatalog]
    recheck_fallback: NotRequired[str]


OPERATIONS = TypeAdapter(list[Operation])
TEST_READ = TypeAdapter(TestRead)
SETTINGS = TypeAdapter(ReviewGrouping)
PROPOSAL = TypeAdapter(Proposal)
RESULT = TypeAdapter(GroupResult)
CHECKPOINT = TypeAdapter(Checkpoint)


def validate[T](adapter: TypeAdapter[T], value: object, action: str) -> T:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError as exc:
        raise Invalid(validation_message(action, exc, adapter)) from None
