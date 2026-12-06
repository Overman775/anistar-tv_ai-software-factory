"""Requests and durable checkpoints of the controlling checkout."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.graphs.definition import Action, Definition, Selection, parse
from factory.graphs.program import choose
from factory.isolated_runs.hosts import HostTarget
from factory.runtime.contracts import DispatchStatus
from factory.runtime.workflow_core import digest, require

GRAPH = "isolated-run"
type RunID = Annotated[str, Field(pattern=r"^run-[0-9a-f]{12}$")]
type Commit = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
type Mode = Literal["worktree", "container"]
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


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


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


class Request(Record):
    key: Annotated[str, Field(min_length=1, max_length=200)]
    task: InputText
    mode: Mode | None = None
    predecessor: RunID | None = None
    delivery: Delivery | None = None
    host: str | None = None


class Base(Record):
    commit: Commit
    branch: str | None


class Question(Record):
    id: str
    text: str
    purpose: Literal["choice", "final-failure"] = "choice"
    opened_at: float | None = None


class Answer(Record):
    question: str
    text: InputText
    authorize_failure: bool = False


class Result(Record):
    outcome: Outcome
    reason: str
    accepted_sha: Commit | None = None


class NodeStatus(Record):
    status: DispatchStatus
    attempt: int
    dispatch_id: str | None = None


class JournalStatus(Record):
    revision: int
    status: Literal["active", "completed", "cancelled"]
    nodes: dict[str, NodeStatus]
    answers: dict[str, str]


class Run(Record):
    id: RunID
    request: Request
    definition: str
    definition_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    config_path: str
    mode: Mode
    target: HostTarget | None = Field(default=None, repr=False)
    pr_recipient: PullRequestRecipient | None = Field(default=None, repr=False)
    image: str | None = None
    credential_names: tuple[str, ...] = ()
    codex_auth_file_env: str | None = None
    overlay_sha256: str | None = None
    base: Base | None = None
    source_branch: str | None = None
    predecessor: RunID | None = None
    stage: str
    reserved: bool = False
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
    question: Question | None = None
    answer: Answer | None = None
    archive: str | None = None
    cleanup_requested: bool = False
    delete_requested: bool = False
    delete_acknowledged: bool = False
    create_count: int = 0
    create_intent: str | None = Field(default=None, repr=False)
    admission_blocked: bool = False
    start_attempt_id: str | None = None
    start_confirmed: bool = False
    lost_resource: bool = False
    archive_sha256: str | None = None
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
    delivery_error: str | None = None
    requested_delivery_done: bool = False

    @model_validator(mode="after")
    def check_definition(self) -> Run:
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
    def operation(self) -> str:
        node = graph(self.definition, remote=self.target is not None).nodes[self.stage]
        if isinstance(node, Selection):
            return node.decision
        assert isinstance(node, Action)
        return node.operation

    def transition(self, outcome: str, **updates: object) -> Run:
        node = graph(self.definition, remote=self.target is not None).nodes[self.stage]
        require(isinstance(node, Selection), f"{self.stage} cannot accept {outcome}")
        assert isinstance(node, Selection)
        target, problem = choose(outcome, node.routes, {outcome: lambda value: value == outcome})
        require(target, f"Host graph {self.stage}: {problem}")
        return self.model_copy(update={"stage": target, **updates})

    def public(self, *, detail: bool = False) -> dict[str, object]:
        record = self.model_dump(
            mode="json",
            exclude={
                "definition": True,
                "request": {"task"},
                "target": True,
                "pr_recipient": True,
                "create_intent": True,
                "recovery_seen": True,
                "waits": True,
                "provider_waits": True,
            },
        )
        if not detail:
            record.pop("answer", None)
            if isinstance(journal := record.get("journal_status"), dict):
                journal.pop("answers", None)
        if self.finished_at is not None:
            action = "retrieve" if self.result and self.result.accepted_sha else "inspect"
        elif self.stop_reason:
            action = "recover" if self.reason else "wait"
        elif self.admission_blocked or self.recovery_hold:
            action = "recover"
        else:
            action = {"owner": "answer", "reconciliation": "recover-or-stop"}.get(
                self.operation, "wait"
            )
        record["next_action"] = action
        if self.target is not None and self.question_at is not None:
            record["answer_deadline"] = self.question_at + 24 * 60 * 60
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
