"""Requests and durable checkpoints of the controlling checkout."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.graphs.definition import Action, Definition, Selection, parse
from factory.graphs.program import choose
from factory.runtime.contracts import DispatchStatus
from factory.runtime.workflow_core import digest, require

GRAPH = "isolated-run"
type RunID = Annotated[str, Field(pattern=r"^run-[0-9a-f]{12}$")]
type Commit = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
type Mode = Literal["worktree", "container"]
type Outcome = Literal["completed", "failed", "cancelled"]
type InputText = Annotated[str, Field(min_length=1, max_length=262_144)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class BranchDelivery(Record):
    kind: Literal["branch"] = "branch"
    branch: Annotated[str, Field(min_length=1)]


class PullRequestDelivery(Record):
    kind: Literal["pr"] = "pr"
    base: str | None = None
    remote: str = "origin"


type Delivery = Annotated[BranchDelivery | PullRequestDelivery, Field(discriminator="kind")]


class Request(Record):
    key: Annotated[str, Field(min_length=1, max_length=200)]
    task: InputText
    mode: Mode | None = None
    predecessor: RunID | None = None
    delivery: Delivery | None = None


class Base(Record):
    commit: Commit
    branch: str | None


class Question(Record):
    id: str
    text: str
    purpose: Literal["choice", "final-failure"] = "choice"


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
        require(self.stage in graph(self.definition).nodes, "Unknown host graph stage")
        return self

    @property
    def operation(self) -> str:
        node = graph(self.definition).nodes[self.stage]
        if isinstance(node, Selection):
            return node.decision
        assert isinstance(node, Action)
        return node.operation

    def transition(self, outcome: str, **updates: object) -> Run:
        node = graph(self.definition).nodes[self.stage]
        require(isinstance(node, Selection), f"{self.stage} cannot accept {outcome}")
        assert isinstance(node, Selection)
        target, problem = choose(outcome, node.routes, {outcome: lambda value: value == outcome})
        require(target, f"Host graph {self.stage}: {problem}")
        return self.model_copy(update={"stage": target, **updates})

    def public(self, *, detail: bool = False) -> dict[str, object]:
        record = self.model_dump(mode="json", exclude={"definition": True, "request": {"task"}})
        if not detail:
            record.pop("answer", None)
            if isinstance(journal := record.get("journal_status"), dict):
                journal.pop("answers", None)
        if self.finished_at is not None:
            action = "retrieve" if self.result and self.result.accepted_sha else "inspect"
        elif self.stop_reason:
            action = "recover" if self.reason else "wait"
        else:
            action = {"owner": "answer", "reconciliation": "recover-or-stop"}.get(
                self.operation, "wait"
            )
        record["next_action"] = action
        return record


DECISIONS = {
    "queue",
    "preparation",
    "startup",
    "observation",
    "owner",
    "reconciliation",
    "stop",
    "archive",
    "cleanup",
}


@lru_cache(maxsize=32)
def graph(raw: str) -> Definition:
    definition = parse(GRAPH, raw)
    for node in definition.nodes.values():
        require(
            isinstance(node, Selection)
            and node.decision in DECISIONS
            or isinstance(node, Action)
            and node.operation == "record-outcome"
            and node.after is None,
            "Invalid isolated run operation",
        )
    return definition


def read_graph(config: Path) -> str:
    path = config.parent / "graphs" / f"{GRAPH}.yaml"
    require(not path.is_symlink() and not path.parent.is_symlink(), f"Invalid graph path: {path}")
    raw = path.read_text(encoding="utf-8")
    graph(raw)
    return raw
