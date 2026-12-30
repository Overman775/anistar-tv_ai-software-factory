"""Requests and durable checkpoints of the controlling checkout."""

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, model_validator

from factory.contracts.admission import WorkerAdmission, WorkerScope
from factory.contracts.runs import FactSource
from factory.graphs.definition import Action, Definition, Selection, parse
from factory.isolated_runs.hosts import HostTarget
from factory.isolated_runs.worktree_input import InputFile, WorktreeInput
from factory.locations import CopyGrant
from factory.runtime.contracts import DispatchStatus, LockedGraph
from factory.runtime.history.artifact_ref import (
    ARTIFACT_PAGE_BYTES,
    ArtifactDeferred,
    ArtifactDocument,
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
    Descriptor,
)
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require

GRAPH = "isolated-run"
TIMEOUT_REASON = "Owner answer deadline expired"
UNPROVED_RETIREMENT = "Previous observation execution retirement is unknown"
type RunID = Annotated[str, Field(pattern=r"^run-[0-9a-f]{12}$")]
type Commit = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
type Mode = Literal["shared", "worktree", "container"]
type Outcome = Literal["completed", "failed", "cancelled"]
type WaitReason = Literal[
    "admission",
    "dependency",
    "configuration",
    "maintenance",
    "project_slot",
    "host_slot",
    "connectivity",
    "owner",
    "worker_pool",
    "provider",
    "manual",
]
type InputText = Annotated[str, Field(min_length=1, max_length=262_144)]
type SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class AnswerExpired(Invalid):
    """The Control clock ruled out a new answer."""


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class CollectionGrant(Record):
    """The host's original collection decision and execution policy identity."""

    allowed: bool
    policy_sha256: SHA256

    def identity(self, scope: WorkerScope, profile_id: str) -> str:
        return graph_identity(
            [scope.model_dump(mode="json"), profile_id, self.policy_sha256, self.allowed]
        )


class WaitSpan(Record):
    reason: WaitReason
    began_at: float
    ended_at: float | None = None


class BranchDelivery(Record):
    kind: Literal["branch"] = "branch"
    branch: Annotated[str, Field(min_length=1)]


class PullRequestDelivery(Record):
    kind: Literal["pr"] = "pr"
    base: str | None = None
    remote: str = "origin"


type Delivery = Annotated[BranchDelivery | PullRequestDelivery, Field(discriminator="kind")]


class PullRequestRecipient(Record):
    remote: str
    repository: str = Field(repr=False)


class DeliveryIntent(Record):
    result_id: SHA256
    target: Delivery
    checkout_sha256: SHA256
    recipient: PullRequestRecipient | None = None
    push_started: bool = False
    effect_started: bool = False

    @model_validator(mode="after")
    def validate_target(self) -> DeliveryIntent:
        if isinstance(self.target, PullRequestDelivery):
            require(
                self.target.base is not None
                and self.recipient is not None
                and self.target.remote == self.recipient.remote,
                "PR intent needs a named base and recipient",
            )
        else:
            require(self.recipient is None and not self.push_started, "Invalid branch intent")
        return self


class Request(Record):
    key: Annotated[str, Field(min_length=1, max_length=200)]
    task: InputText
    mode: Literal["worktree", "container"] | None = None
    predecessor: RunID | None = None
    delivery: Delivery | None = None
    host: str | None = None
    snapshot: SHA256 | None = None
    include: tuple[str, ...] = ()
    accept_local_commit: bool = False


class TerminalAuthority(Record):
    request_sha256: SHA256
    accept_local_commit: bool
    supplemental: tuple[InputFile, ...] = ()
    excluded: tuple[str, ...] = ()


def owned_outputs(graph: LockedGraph) -> frozenset[str]:
    return frozenset(path for node in graph["nodes"] for path in node.get("owns", []))


class IntakeSnapshot(Record):
    graph: LockedGraph
    graph_sha256: SHA256
    policy_sha256: SHA256
    source_files: dict[str, SHA256]
    decomposition_directories: dict[str, SHA256] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_graph(self) -> IntakeSnapshot:
        require(self.graph_sha256 == graph_identity(self.graph), "Run intake graph changed")
        return self


class FrozenIntake(IntakeSnapshot):
    proposal_id: SHA256


class Base(Record):
    commit: Commit
    branch: str | None


class Question(Record):
    id: str
    text: str
    purpose: Literal["choice", "final-failure"] = "choice"
    opened_at: float | None = None


class PilotQuestionView(Record):
    id: str
    text: str
    task_id: str | None = None
    node_id: str | None = None
    waiting_generation: str | None = None
    purpose: Literal["choice", "final-failure"]
    dispatch_id: str
    epoch: int
    delivery: Literal["open", "saved", "unknown", "accepted", "closed"]
    command_id: str | None = None
    opened_at: float | None = None


class QuestionExpiry(Record):
    run_id: RunID
    start_attempt_id: str
    question_id: str
    dispatch_id: str
    epoch: int
    kind: Literal["owner", "worker"]

    @property
    def command_id(self) -> str:
        return graph_identity(self.model_dump(mode="json"))


class ExpiryReceipt(Record):
    command: QuestionExpiry
    applied: bool


class Answer(Record):
    question: str
    text: InputText
    authorize_failure: bool = False


class Result(Record):
    outcome: Outcome
    reason: str
    accepted_sha: Commit | None = None

    @property
    def identity(self) -> str:
        return graph_identity(self.model_dump(mode="json"))


COLLECT_OUTPUT = "collect.bin"
COLLECT_REQUEST_BYTES = 8 * 1024
COLLECT_HEADER_BYTES = 256 * 1024
CLOSED_JOURNAL_BYTES = 16 * 1024 * 1024
CLOSED_JOURNAL_DEPTH = 96
CLOSED_JOURNAL_MEMBERS = 262_144
LIVE_COLLECT_SECONDS = 8.0
CLOSED_COLLECT_SECONDS = 120.0


def _collect_range(value: object) -> object:
    return ArtifactRange(**value) if isinstance(value, dict) else value


def _collect_entry(value: object) -> object:
    if isinstance(value, dict):
        require(value.keys() == {"ordinal", "descriptor"}, "Invalid collect artifact fields")
        return ArtifactEntry(value["ordinal"], Descriptor(**value["descriptor"]))
    return value


def _collect_document(value: object) -> object:
    if isinstance(value, dict):
        require(
            value.keys() == {"kind", "key", "payload"}
            and all(type(item) is str for item in value.values()),
            "Invalid collect document fields",
        )
        return ArtifactDocument(**value)
    return value


type CollectEntries = Annotated[
    tuple[Annotated[ArtifactEntry, BeforeValidator(_collect_entry)], ...], Field(strict=False)
]
type CollectDocuments = Annotated[
    tuple[Annotated[ArtifactDocument, BeforeValidator(_collect_document)], ...], Field(strict=False)
]
type PacketRow = Annotated[tuple[str, str, str, str, int, int], Field(strict=False)]
type SearchRow = Annotated[
    tuple[int, str, str, str, int, str, str, str | None, int], Field(strict=False)
]
type HitRow = Annotated[tuple[int, int, str, str, str], Field(strict=False)]
type SearchEvidenceRow = Annotated[tuple[int, str, str], Field(strict=False)]
type ApplicationRow = Annotated[tuple[str, str, str, str, str], Field(strict=False)]


class CollectRequest(Record):
    """The controller selects a single private operation for its current source."""

    source: FactSource
    profile_id: str | None
    collection: CollectionGrant | None
    request_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    purpose: Literal["artifacts", "closure"]
    window: Annotated[ArtifactRange, BeforeValidator(_collect_range)] | None = None
    result: Result | None = None
    seal: SHA256 | None = None

    @model_validator(mode="after")
    def check_purpose(self) -> CollectRequest:
        window = self.window
        if self.purpose == "closure":
            require(
                window is None and self.result is not None and self.seal is None,
                "Invalid closure request",
            )
        else:
            require(window is not None, "Artifact collection requires a range")
            assert window is not None
            if self.result is None:
                window.validate()
                require(
                    window.byte_limit <= ARTIFACT_PAGE_BYTES and self.seal is None,
                    "Live collection budget or closure differs",
                )
            else:
                window.validate_closed()
                require(self.seal is not None, "Invalid terminal artifact range or budget")
        return self

    @property
    def identity(self) -> str:
        return graph_identity(self.model_dump(mode="json"))

    @property
    def result_identity(self) -> str | None:
        return self.result.identity if self.result is not None else None

    @property
    def timeout(self) -> float:
        return CLOSED_COLLECT_SECONDS if self.result is not None else LIVE_COLLECT_SECONDS

    @property
    def output_limit(self) -> int:
        if self.window is not None:
            return 4 + COLLECT_HEADER_BYTES + self.window.byte_limit
        return 4 + CLOSED_JOURNAL_BYTES


class TerminalObserveRequest(Record):
    source: FactSource
    profile_id: str | None
    collection: CollectionGrant | None
    request_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    result_identity: SHA256

    @property
    def identity(self) -> str:
        return graph_identity(self.model_dump(mode="json"))


class CollectReceipt(Record):
    """The finite stdout acknowledgement carries identity and size only."""

    request: SHA256
    sha256: SHA256
    size: Annotated[int, Field(gt=4, le=(1 << 63) - 1)]


class CollectedArtifacts(Record):
    """The frame header precedes tightly packed bodies in the same ordinal order."""

    request: SHA256
    head: Annotated[int, Field(ge=0)]
    entries: CollectEntries
    deferred: bool

    def reply(self, request: CollectRequest) -> ArtifactPage | ArtifactDeferred:
        window = request.window
        require(self.request == request.identity and window is not None, "Artifact request changed")
        assert window is not None
        run_id = request.source.address.run_id
        if self.deferred:
            require(len(self.entries) == 1, "Deferred transfer must name a single artifact")
            reply: ArtifactPage | ArtifactDeferred = ArtifactDeferred(
                run_id, window, self.head, self.entries[0]
            )
        else:
            reply = ArtifactPage(run_id, window, self.head, self.entries)
        reply.validate()
        return reply


class ClosedJournal(Record):
    """The ordered logical rows of one sealed run, without copies of artifact bodies."""

    format_version: Literal[1] = 1
    source: FactSource
    profile_id: str | None
    collection: CollectionGrant | None
    result: Result
    seal: SHA256
    state: dict[str, JsonValue]
    source_collection: bool
    collection_binding: SHA256 | None
    entries: CollectEntries
    documents: CollectDocuments
    packets: Annotated[tuple[PacketRow, ...], Field(strict=False)]
    searches: Annotated[tuple[SearchRow, ...], Field(strict=False)]
    hits: Annotated[tuple[HitRow, ...], Field(strict=False)]
    search_evidence: Annotated[tuple[SearchEvidenceRow, ...], Field(strict=False)]
    applications: Annotated[tuple[ApplicationRow, ...], Field(strict=False)]
    review_cuts: dict[str, SHA256]
    review_documents: CollectDocuments


def _unique_collect_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        require(key not in result, "Duplicate collect field")
        result[key] = value
    return result


def _collect_float(value: str) -> float:
    parsed = float(value)
    require(math.isfinite(parsed), "Invalid collect number")
    return parsed


_JSON_PUNCTUATION = re.compile(r'["\\{}\[\],:]')
_JSON_PUNCTUATION_BYTES = re.compile(_JSON_PUNCTUATION.pattern.encode())


def bound_collect_shape(raw: bytes | str, remaining: int | None = None) -> int:
    """Track structural tokens before the strict decoder allocates containers."""
    limit = CLOSED_JOURNAL_MEMBERS if remaining is None else remaining
    positions = (
        (match.start() for match in _JSON_PUNCTUATION_BYTES.finditer(raw))
        if isinstance(raw, bytes)
        else (match.start() for match in _JSON_PUNCTUATION.finditer(raw))
    )
    depth = 0
    members = 0
    string = False
    escaped = -1
    for position in positions:
        char = raw[position]
        token = ord(char) if isinstance(char, str) else char
        if string:
            if position == escaped:
                continue
            if token == 92:  # backslash
                escaped = position + 1
            elif token == 34:  # quote
                string = False
            continue
        if token == 34:
            string = True
            continue
        if token in b"{[":
            depth += 1
        elif token in b"}]":
            depth -= 1
        members += 1
        require(0 <= depth <= CLOSED_JOURNAL_DEPTH, "Collect document nesting exceeds its limit")
        require(members <= limit, "Collect document member count exceeds its limit")
    return members


@dataclass
class ClosedReadBudget:
    bytes_left: int = CLOSED_JOURNAL_BYTES
    members_left: int = CLOSED_JOURNAL_MEMBERS

    def take(self, size: int, members: int = 1) -> None:
        require(0 <= size <= self.bytes_left, "Closed journal exceeds its metadata budget")
        require(0 <= members <= self.members_left, "Closed journal exceeds its row budget")
        self.bytes_left -= size
        self.members_left -= members


def decode_collect[T: Record](model: type[T], value: str | bytes, limit: int) -> T:
    """Check strict JSON before validating typed wire records, without logging inputs."""
    try:
        require(0 < len(value) <= limit, "Collect document exceeds its byte limit")
        raw = value.encode() if isinstance(value, str) else value
        require(0 < len(raw) <= limit, "Collect document exceeds its byte limit")
        bound_collect_shape(raw)
        checked = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_collect_fields,
            parse_constant=_collect_float,
            parse_float=_collect_float,
        )
        return model.model_validate(checked)
    except ValueError, TypeError, RecursionError:
        raise Invalid("Invalid collect document") from None


class ApplyImage(Record):
    sha256: SHA256
    mode: Annotated[int, Field(ge=0, le=0o777)]


class ApplyIntent(Record):
    key: Annotated[str, Field(min_length=1, max_length=200)]
    preview_sha256: SHA256
    result_id: SHA256
    source_sha256: SHA256
    before: dict[str, ApplyImage | None]
    after: dict[str, ApplyImage | None]
    started: bool = False
    confirmed: bool = False
    combined_sha256: SHA256 | None = None

    @model_validator(mode="after")
    def validate_images(self) -> ApplyIntent:
        require(
            self.before
            and self.before.keys() == self.after.keys()
            and all(before != self.after[path] for path, before in self.before.items())
            and (self.started or not self.confirmed),
            "Incomplete owner apply intent",
        )
        return self


class NodeStatus(Record):
    status: DispatchStatus
    attempt: int
    dispatch_id: str | None = None


class JournalStatus(Record):
    revision: int
    status: Literal["active", "completed", "cancelled"]
    nodes: dict[str, NodeStatus]
    answers: dict[str, str]


class DetachedApproval(Record):
    generation: SHA256
    runtime_sha256: SHA256
    owner_policy_sha256: SHA256
    integrations: tuple[str, ...] = ()


class DockerApproval(DetachedApproval):
    endpoint: str


class ObserverReservation(Record):
    source: FactSource
    nonce: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    purpose: Literal["observe", "terminal_collect"] = "observe"
    request_identity: SHA256 | None = None
    phase: Literal["observe", "produce", "stat"] | None = None
    execution_id: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, repr=False
    )
    docker_command_sha256: SHA256 | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    local_file: tuple[int, int] | None = Field(default=None, repr=False)
    # Missing proof covers older records and sessions that could have dispatched collection.
    no_transfer_authorized: bool = Field(
        default=False, repr=False, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def check_purpose(self) -> ObserverReservation:
        terminal = self.purpose == "terminal_collect"
        require(
            terminal == (self.request_identity is not None) == (self.phase is not None),
            "Invalid persisted observation or terminal collect permit",
        )
        require(
            self.local_file is None or not terminal and self.execution_id is None,
            "Invalid local observation proof",
        )
        require(
            not self.no_transfer_authorized or not terminal and self.local_file is None,
            "Invalid live observation transfer proof",
        )
        require(
            self.docker_command_sha256 is None
            or not terminal
            and self.execution_id is not None
            and re.fullmatch(r"[0-9a-f]{64}", self.execution_id) is not None,
            "Invalid Docker observation execution proof",
        )
        return self

    @property
    def known_single_sandbox_command(self) -> bool:
        return (
            self.docker_command_sha256 is None
            and self.execution_id is not None
            and (self.phase in {"observe", "produce"} or self.no_transfer_authorized)
        )

    @property
    def known_single_docker_observer(self) -> bool:
        return self.docker_command_sha256 is not None and self.no_transfer_authorized


class ReaderRecovery(Record):
    """One exhausted, positively retired reader and its explicit restart request."""

    source: FactSource
    nonce: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    retained_wait: tuple[WaitReason, str | None] | None = None
    requested: bool = False


class OwnerAnswerDelivery(Record):
    source: FactSource
    question_id: str
    nonce: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    confirmed: bool = False


class Run(Record):
    id: RunID
    request: Request
    definition: str
    definition_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    pilot_bundle_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    intake: FrozenIntake | None = Field(default=None, repr=False)
    config_path: str
    profile_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    collection: CollectionGrant | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    mode: Mode
    target: HostTarget | None = Field(default=None, repr=False)
    pr_recipient: PullRequestRecipient | None = Field(default=None, repr=False)
    image: str | None = None
    docker_approval: DockerApproval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sandbox_approval: DetachedApproval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    credential_names: tuple[str, ...] = ()
    codex_auth_file_env: str | None = None
    overlay_sha256: str | None = None
    answer_timeout: Annotated[int, Field(gt=0)] | None = None
    base: Base | None = None
    source_branch: str | None = None
    original_head: Commit | None = None
    private_input: WorktreeInput | None = Field(default=None, repr=False)
    private_generation: SHA256 | None = Field(default=None, repr=False)
    worktree_setup: tuple[str, ...] = ()
    predecessor: RunID | None = None
    predecessor_result_id: SHA256 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stage: str
    reserved: bool = False
    copy_grant: CopyGrant | None = Field(default=None, repr=False)
    task_copy_grants: dict[str, CopyGrant] = Field(default_factory=dict, repr=False)
    created_at: float
    admitted_at: float | None = None
    preparation_at: float | None = None
    prepared_at: float | None = None
    started_at: float | None = None
    first_worker_at: float | None = None
    finished_at: float | None = None
    resource_id: str | None = None
    image_id: str | None = None
    journal: str | None = None
    journal_status: JournalStatus | None = None
    start_requested: bool = False
    stop_reason: str | None = None
    reason: str | None = None
    result: Result | None = None
    result_id: SHA256 | None = Field(default=None, exclude=True)
    result_generation: SHA256 | None = Field(default=None, repr=False)
    terminal_input_id: SHA256 | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    question: Question | None = None
    questions: tuple[PilotQuestionView, ...] = ()
    answer: Answer | None = None
    owner_answer_history: dict[str, Answer] = Field(default_factory=dict, repr=False)
    owner_answer_delivery: OwnerAnswerDelivery | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    question_expiries: dict[str, ExpiryReceipt | QuestionExpiry] = Field(
        default_factory=dict, repr=False
    )
    cleanup_requested: bool = False
    delete_requested: bool = False
    delete_acknowledged: bool = False
    create_count: int = 0
    create_intent: str | None = Field(default=None, repr=False)
    admission_blocked: bool = False
    start_attempt_id: str | None = None
    start_confirmed: bool = False
    worker_admissions: dict[str, WorkerAdmission] = Field(default_factory=dict, repr=False)
    observer_pending: ObserverReservation | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    reader_recovery: ReaderRecovery | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    stop_applied: bool = False
    lost_resource: bool = False
    platform: str | None = None
    answer_at: float | None = None
    question_at: float | None = None
    diagnostic: dict[str, object] | None = None
    recovery_seen: tuple[str, ...] = ()
    recovery_hold: str | None = None
    wait_reason: WaitReason | None = None
    waits: tuple[WaitSpan, ...] = ()
    provider_waits: dict[str, tuple[WaitSpan, ...]] = Field(default_factory=dict)
    routes: tuple[dict[str, object], ...] = ()
    metrics: dict[str, object] = Field(default_factory=dict)
    deliveries: dict[str, str] = Field(default_factory=dict)
    delivery_intents: dict[str, DeliveryIntent] = Field(
        default_factory=dict, repr=False, exclude_if=lambda value: not value
    )
    delivery_error: str | None = None
    requested_delivery_done: bool = False
    owner_apply: ApplyIntent | None = Field(default=None, repr=False)

    @property
    def detached_approval(self) -> DetachedApproval | None:
        return self.docker_approval or self.sandbox_approval

    @model_validator(mode="after")
    def check_definition(self) -> Run:
        require(
            (self.profile_id is None) == (self.collection is None),
            "Run collection and profile must be bound together",
        )
        if self.collection is not None and self.intake is not None:
            approval = self.detached_approval
            original = (
                approval.owner_policy_sha256 if approval is not None else self.intake.policy_sha256
            )
            require(self.collection.policy_sha256 == original, "Run collection policy changed")
        if self.docker_approval is not None:
            require(
                self.mode == "container"
                and self.target is None
                and self.image is not None
                and self.intake is not None,
                "Detached Docker approval requires an installed local container run",
            )
        if self.sandbox_approval is not None:
            require(
                self.docker_approval is None
                and self.mode == "container"
                and self.target is not None
                and self.target.qualification is not None
                and self.target.qualification.codex_lease is None
                and self.image == self.target.qualification.image
                and self.request.host == self.target.name
                and self.intake is not None
                and not self.credential_names
                and self.codex_auth_file_env is None
                and self.predecessor is None
                and self.request.delivery is None
                and self.overlay_sha256 is None,
                "Detached OpenSandbox approval requires its pinned image and qualified host",
            )
        if self.private_input is not None:
            require(
                self.mode == "worktree"
                and self.request.mode == "worktree"
                and self.request.snapshot is not None
                and self.private_generation is not None
                and self.request.accept_local_commit
                and self.request.predecessor is None
                and self.predecessor is None
                and self.request.delivery is None
                and self.target is None
                and self.base is not None
                and self.base.commit == self.private_input.commit
                and self.original_head == self.private_input.preview.head
                and self.private_input.preview.branch
                == (f"refs/heads/{self.source_branch}" if self.source_branch else None)
                and self.private_input.ref == f"refs/factory/input/worktree/{self.id}",
                "Invalid private Worktree binding",
            )
        require(self.mode != "shared" or self.intake is not None, "Shared runs need frozen intake")
        require(
            self.intake is None
            or (self.intake.proposal_id == self.request.task and self.pilot_bundle_sha256 is None),
            "Run intake belongs to another request",
        )
        require(
            digest(self.definition.encode("utf-8")) == self.definition_sha256,
            "Host graph definition digest mismatch",
        )
        require(
            self.stage in graph(self.definition, remote=self.target is not None).nodes,
            "Unknown host graph stage",
        )
        require(
            (self.target is None and self.request.host is None)
            or self.target is not None
            and self.target.name == self.request.host
            and self.mode == "container",
            "Invalid isolated run host binding",
        )
        return self

    @property
    def terminal_authority(self) -> TerminalAuthority:
        preview = self.private_input.preview if self.private_input is not None else None
        return TerminalAuthority(
            request_sha256=graph_identity(self.request.model_dump(mode="json")),
            accept_local_commit=self.request.accept_local_commit,
            supplemental=preview.supplemental if preview is not None else (),
            excluded=preview.excluded if preview is not None else (),
        )

    @property
    def operation(self) -> str:
        node = graph(self.definition, remote=self.target is not None).nodes[self.stage]
        if isinstance(node, Selection):
            return node.decision
        assert isinstance(node, Action)
        return node.operation

    def deadline(self, opened_at: float | None) -> float | None:
        if self.target is None or self.answer_timeout is None or opened_at is None:
            return None
        return opened_at + self.answer_timeout

    @property
    def pending_expiry(self) -> QuestionExpiry | None:
        return next(
            (
                command
                for command in self.question_expiries.values()
                if isinstance(command, QuestionExpiry)
            ),
            None,
        )

    def queue_expiry(self, command: QuestionExpiry) -> Run:
        if command.question_id in self.question_expiries:
            return self
        return self.model_copy(
            update={"question_expiries": {**self.question_expiries, command.question_id: command}}
        )

    def question_expiry(self, question_id: str) -> QuestionExpiry | None:
        saved = self.question_expiries.get(question_id)
        return saved.command if isinstance(saved, ExpiryReceipt) else saved

    def owner_expiry(self, now: float) -> QuestionExpiry | None:
        question, dispatch = self.question, self.start_attempt_id
        if question is None or dispatch is None:
            return None
        deadline = self.deadline(question.opened_at)
        if deadline is None or now < deadline:
            return None
        return QuestionExpiry(
            run_id=self.id,
            start_attempt_id=dispatch,
            question_id=question.id,
            dispatch_id=dispatch,
            epoch=0,
            kind="owner",
        )

    def worker_expiry(self, question: PilotQuestionView, now: float) -> QuestionExpiry | None:
        deadline = self.deadline(question.opened_at)
        if deadline is None or now < deadline or self.start_attempt_id is None:
            return None
        return QuestionExpiry(
            run_id=self.id,
            start_attempt_id=self.start_attempt_id,
            question_id=question.id,
            dispatch_id=question.dispatch_id,
            epoch=question.epoch,
            kind="worker",
        )

    def transition(self, outcome: str, **updates: object) -> Run:
        from factory.graphs.program import choose

        node = graph(self.definition, remote=self.target is not None).nodes[self.stage]
        require(isinstance(node, Selection), f"{self.stage} cannot accept {outcome}")
        assert isinstance(node, Selection)
        target, problem = choose(outcome, node.routes, {outcome: lambda value: value == outcome})
        require(target, f"Host graph {self.stage}: {problem}")
        return self.model_copy(update={"stage": target, **updates})

    def reader_recovery_matches(self, *, requested: bool) -> bool:
        hold = self.reader_recovery
        if hold is None:
            return False
        expected = hold.retained_wait or (
            (None, None) if requested else ("manual", "observation-interrupted")
        )
        return (
            hold.requested == requested
            and (self.wait_reason, self.reason) == expected
            and self.reason != UNPROVED_RETIREMENT
            and self.intake is not None
            and self.detached_approval is None
            and self.reserved
            and self.prepared_at is not None
            and self.started_at is not None
            and (self.mode != "container" or self.start_confirmed)
            and self.operation in {"observation", "owner", "reconciliation"}
            and self.finished_at is None
            and self.result is None
            and not self.lost_resource
            and not self.stop_reason
            and self.observer_pending is None
            and self.pending_expiry is None
            and (
                self.recovery_hold is None
                or (
                    not requested
                    and self.operation == "reconciliation"
                    and hold.retained_wait is not None
                )
            )
            and (self.id, self.resource_id, self.start_attempt_id)
            == (hold.source.address.run_id, hold.source.resource_id, hold.source.start_attempt_id)
        )

    def public(self, *, detail: bool = False) -> dict[str, object]:
        record = self.model_dump(
            mode="json",
            exclude={
                "definition": True,
                "request": {"task"},
                "target": True,
                "pr_recipient": True,
                "delivery_intents": True,
                "predecessor_result_id": True,
                "create_intent": True,
                "copy_grant": True,
                "recovery_seen": True,
                "waits": True,
                "provider_waits": True,
                "pilot_bundle_sha256": True,
                "intake": True,
                "collection": True,
                "private_input": True,
                "private_generation": True,
                "result_generation": True,
                "terminal_input_id": True,
                "worktree_setup": True,
                "owner_answer_history": True,
                "owner_answer_delivery": True,
                "question_expiries": True,
                "worker_admissions": True,
                "owner_apply": True,
                "observer_pending": True,
                "reader_recovery": True,
                "questions": {"__all__": {"command_id"}},
            },
        )
        record["private_start"] = self.private_input is not None
        if self.result_id is None:
            record["result"] = None
        else:
            record["result_id"] = self.result_id
        if self.owner_apply is not None:
            record["apply_state"] = "applied" if self.owner_apply.confirmed else "pending"
        if not self.questions:
            record.pop("questions", None)
        if not detail:
            record.pop("answer", None)
            if isinstance(journal := record.get("journal_status"), dict):
                journal.pop("answers", None)
        if self.finished_at is not None:
            action = "retrieve" if self.result and self.result.accepted_sha else "inspect"
            if self.owner_apply is not None and not self.owner_apply.confirmed:
                action = "reconcile_apply"
        elif self.stop_reason or self.pending_expiry is not None:
            action = "recover" if self.reason else "wait"
        elif self.admission_blocked or self.recovery_hold:
            action = "recover"
        elif self.reader_recovery_matches(requested=False):
            action = "recover"
            if self.reader_recovery and self.reader_recovery.retained_wait:
                record["reason"] = "observation-interrupted" + (
                    f" ({self.reason})" if self.reason else ""
                )
        elif self.reader_recovery_matches(requested=True):
            action = "wait"
            record["reason"] = self.reason or "observation-interrupted"
        else:
            action = {"owner": "answer", "reconciliation": "recover-or-stop"}.get(
                self.operation,
                "answer" if any(q.delivery == "open" for q in self.questions) else "wait",
            )
        record["next_action"] = action
        if (
            self.question is not None
            and (deadline := self.deadline(self.question.opened_at)) is not None
        ):
            record["answer_deadline"] = deadline
        if self.pending_expiry is not None and self.result is None and not self.stop_reason:
            record["answer_expiry_pending"] = True
        if self.target is not None and self.questions:
            questions = record["questions"]
            assert isinstance(questions, list)
            for index, question in enumerate(self.questions):
                if (deadline := self.deadline(question.opened_at)) is not None:
                    questions[index]["answer_deadline"] = deadline
                expiry = self.question_expiries.get(question.id)
                if isinstance(expiry, ExpiryReceipt) and expiry.applied:
                    questions[index]["delivery"] = "expired"
        return record

    @property
    def create_limit(self) -> int:
        node = graph(self.definition, remote=True).nodes[self.stage]
        assert isinstance(node, Selection) and node.decision == "preparation" and node.limit
        return node.limit


LOCAL_ROUTES = {
    "queue": {"admitted": "preparation", "cancelled": "record-outcome"},
    "preparation": {"ready": "startup", "failed": "archive", "stop": "stop"},
    "startup": {"started": "observation", "failed": "archive", "stop": "stop"},
    "observation": {
        "question": "owner",
        "reconcile": "reconciliation",
        "terminal": "archive",
        "stop": "stop",
    },
    "owner": {
        "answered": "observation",
        "reconcile": "reconciliation",
        "terminal": "archive",
        "stop": "stop",
    },
    "reconciliation": {"active": "observation", "terminal": "archive", "stop": "stop"},
    "stop": {"settled": "archive"},
    "archive": {"docker": "cleanup", "retained": "record-outcome"},
    "cleanup": {"removed": "record-outcome"},
}
REMOTE_ROUTES = {
    "preparation": {"requeue": "queue"},
    "archive": {"opensandbox": "cleanup", "lost": "record-outcome"},
}


def _operation(node: Selection | Action) -> str:
    return node.decision if isinstance(node, Selection) else node.operation


@lru_cache(maxsize=32)
def graph(raw: str, *, remote: bool = False) -> Definition:
    definition = parse(GRAPH, raw)
    operations: dict[str, str] = {}
    seen: set[str] = set()
    for name, node in definition.nodes.items():
        if not isinstance(node, (Selection, Action)):
            raise ValueError(f"{GRAPH}/{name}: unexpected nested workflow")
        operation = _operation(node)
        require(operation not in seen, f"{GRAPH}/{name}: duplicate operation {operation}")
        seen.add(operation)
        operations[name] = operation
    require(seen == {*LOCAL_ROUTES, "record-outcome"}, f"{GRAPH}: invalid host operations")
    require(operations[definition.entry] == "queue", f"{GRAPH}: entry must be the queue")
    require(not definition.assignments, f"{GRAPH}: unexpected assignment")
    complete = remote or any(
        isinstance(node, Selection)
        and any(route.outcome in REMOTE_ROUTES.get(node.decision, {}) for route in node.routes)
        for node in definition.nodes.values()
    )
    for name, node in definition.nodes.items():
        address = f"{GRAPH}/{name}"
        if isinstance(node, Action):
            require(
                node.operation == "record-outcome" and node.after is None,
                f"{address}: invalid final operation",
            )
            continue
        assert isinstance(node, Selection)
        expected = LOCAL_ROUTES[node.decision] | (
            REMOTE_ROUTES.get(node.decision, {}) if complete else {}
        )
        _validate_routes(node, operations, expected, address)
        if complete and node.decision == "preparation":
            require(node.limit == 2, f"{address}: expected create attempt limit 2")
    return definition


def _validate_routes(
    node: Selection, operations: dict[str, str], expected: dict[str, str], address: str
) -> None:
    seen: set[str] = set()
    for route in node.routes:
        outcome = route.outcome
        require(outcome not in seen, f"{address}: duplicate outcome {outcome}")
        require(outcome in expected, f"{address}: unknown outcome {outcome}")
        require(
            not route.requires or set(route.requires) == {outcome},
            f"{address}: outcome {outcome} cannot match",
        )
        require(
            operations[route.target] == expected[outcome],
            f"{address}: wrong target for outcome {outcome}",
        )
        seen.add(outcome)
    require(
        seen == expected.keys(), f"{address}: missing outcomes {sorted(expected.keys() - seen)}"
    )


def read_graph(config: Path, *, remote: bool = False) -> str:
    path = config.parent / "graphs" / f"{GRAPH}.yaml"
    require(not path.is_symlink() and not path.parent.is_symlink(), f"Invalid graph path: {path}")
    raw = path.read_text(encoding="utf-8")
    graph(raw, remote=remote)
    return raw
