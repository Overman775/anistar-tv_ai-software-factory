"""Evaluate the orchestrator's next assignment, acceptance, recovery or wait at a checkpoint."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal, Protocol, cast

from typing_extensions import TypedDict

from factory.graphs.definition import parse
from factory.graphs.program import Handler, Operations, Program, compile_program
from factory.review import graph as review_graph
from factory.runtime import upstream, verifier
from factory.runtime.commands.evidence import check_generated
from factory.runtime.contracts import (
    CommandResult,
    Dispatch,
    Node,
    Report,
    ReportRef,
    ReviewLaunch,
    State,
    WorkerRunner,
    active_commands,
    agent_key,
)
from factory.runtime.packets.content import pending_packet_confirmations
from factory.runtime.reports import finish_requirements, review_findings
from factory.runtime.scheduling import dispatch, escalation
from factory.runtime.scheduling.claim_policy import assignment_ticket as assignment_ticket
from factory.runtime.scheduling.claim_policy import check_contention, next_ticket, waiting_tasks
from factory.runtime.workflow_config import check_capabilities, pool
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    graph_identity,
    relative,
    require,
    snapshot,
)
from factory.runtime.workflow_graph import completed_nodes, execution_graph
from factory.tasks.contracts import Task


class GateEvidence(Protocol):
    root: Path

    def worker_pool_available(self, pool: str, profile_limit: int, dispatch: str) -> bool: ...
    def check_sources(self, state: State, task: Task) -> None: ...
    def check_engine_verification(self, state: State, node: Node) -> None: ...
    def check_current_verification(
        self, state: State, node: Node, report: Report, stale_message: str
    ) -> set[str]: ...


@dataclass(frozen=True)
class Candidate:
    node: Node
    dispatch: Dispatch
    source_holds: tuple[str, ...]
    final_verifier: bool = False


@dataclass(frozen=True)
class Eligible:
    node_id: str
    profile: str
    pool: str
    runner: WorkerRunner
    handle: str | None


@dataclass(frozen=True)
class Assign(Eligible):
    action: Literal["spawn", "continue", "prepare_acp", "run_pydantic"]


def stop_identity(state: State, task: str) -> str:
    stop = state["escalation_stops"][task]
    previous_resolutions = sum(
        e["event"] == "task_resumed" and e.get("task") == task for e in state["events"]
    )
    node = state["nodes"][stop["node_id"]]
    return graph_identity(
        [
            state["run_id"],
            task,
            stop,
            node.get("dispatch_id"),
            node["attempt"],
            previous_resolutions,
        ]
    )


@dataclass(frozen=True)
class Accept:
    node_id: str
    task: Task


@dataclass(frozen=True)
class Hold:
    node_id: str
    reason: str
    corrections: tuple[str, ...] = ()
    targets: tuple[RepairTarget, ...] = ()
    required: str | None = None
    next_role: str | None = None


@dataclass(frozen=True)
class VerificationHold(Hold):
    repair: tuple[str, escalation.CorrectionRequest] | None = None
    approval: CommandResult | None = None


class RepairTarget(TypedDict):
    action: Literal["correct", "retry"]
    node_id: str
    dispatch_id: str
    stage: str
    evidence: ReportRef


def repair_targets(state: State, node: Node) -> tuple[RepairTarget, ...]:
    source = state["nodes"][node["id"]]
    ref = source.get("report_ref")
    if ref is None or source["status"] != "blocked":
        return ()
    owners = escalation.repair_owners(state, node, ref)
    graph = state["graph"]
    targets: list[RepairTarget] = []
    for target in graph["nodes"]:
        if target["id"] not in owners or not (
            dispatch_id := state["nodes"][target["id"]].get("dispatch_id")
        ):
            continue
        agent = graph["agents"][agent_key(target)]
        escalate = agent["role"] == "implementer" and state["config"]["profiles"][
            agent["profile"]
        ].get("escalation")
        stage = (
            "review"
            if node["stage"] == "review"
            else "static"
            if source.get("report", {}).get("stage_result") == "BLOCKED_STATIC_FAILURE"
            else "docs"
            if target["stage"] == "docs"
            else "tests"
        )
        targets.append(
            {
                "action": "correct" if escalate else "retry",
                "node_id": target["id"],
                "dispatch_id": dispatch_id,
                "stage": stage,
                "evidence": ref,
            }
        )
    return tuple(targets)


@dataclass(frozen=True)
class Observe:
    node_id: str


@dataclass(frozen=True)
class Verify:
    node_id: str


type Outcome = Assign | Accept | Hold | Observe | Verify


@dataclass
class Checkpoint:
    run: State
    nodes: dict[str, Node]
    evidence: GateEvidence
    run_blocker: str | None = None
    enqueue_assignment: bool = False
    paths: dict[str, list[str]] = field(default_factory=dict, init=False)
    commands: bool = field(init=False)
    active: bool = field(init=False)
    complete: frozenset[str] = field(init=False)
    ready: frozenset[str] = field(init=False)
    source_stops: dict[str, dict[str, str]] = field(init=False)
    task_waits: set[str] = field(init=False)

    def __post_init__(self) -> None:
        self.source_stops = {
            task: holds
            for task in self.run["graph"]["tasks"]
            if (holds := upstream.pending_prerequisites(self.run, task))
        }
        self.commands = bool(active_commands(self.run))
        self.active = any(d["status"] in escalation.ACTIVE for d in self.run["nodes"].values())
        self.complete = completed_nodes(self.run)
        self.ready = execution_graph(self.nodes).ready(self.complete)
        self.task_waits = waiting_tasks(self.run)

    def record_path(self, candidate: Candidate, path: list[str]) -> None:
        self.paths[candidate.node["id"]] = path

    def authorize(self) -> None:
        require(self.run["status"] == "active", "Run is not active")
        require(not self.run.get("pause_reason"), "Run is paused by user")
        if self.run_blocker is not None:
            raise Invalid(self.run_blocker)

    def authorize_task(self, task: str) -> None:
        self.authorize()
        require(task not in self.task_waits, "Task is waiting for its owner answer")

    def evaluate(self, keys: list[str]) -> dict[str, Outcome]:
        if not keys:
            return {}
        program = orchestrator_graph(self.run["definitions"])
        result = {}
        for key in keys:
            candidate = Candidate(
                self.nodes[key],
                self.run["nodes"][key],
                tuple(self.source_stops.get(self.nodes[key]["task"], {}).values()),
                verifier.is_verifier(self.run, self.nodes[key]),
            )
            result[key] = cast(Outcome, program.run(candidate, state=self))
        return result


@dataclass(frozen=True)
class ReviewRoute:
    launch: ReviewLaunch
    permit: Eligible | Hold


def prepare_final_review(candidate: Candidate, cp: Checkpoint) -> ReviewRoute:
    return ReviewRoute(cp.run["final_review"]["launch"], assignment_gate(candidate, cp))


def embedded_review(route: ReviewRoute, checkpoint: Checkpoint) -> ReviewRoute:
    if isinstance(route.permit, Hold):
        return route
    node_id = route.permit.node_id
    try:
        verifier.accepted_review(checkpoint.evidence.root, checkpoint.run, node_id)
    except (Invalid, OSError, ValueError) as exc:
        return ReviewRoute(route.launch, Hold(node_id, str(exc), required="review_sync"))
    return route


def final_review_delivery(route: ReviewRoute, _: object) -> Eligible | Hold:
    return route.permit


def assignment_gate(candidate: Candidate, cp: Checkpoint) -> Eligible | Hold:
    node = candidate.node
    state, key = cp.run, node["id"]
    try:
        cp.authorize_task(node["task"])
        require(candidate.dispatch["status"] == "pending", "Attempt already issued")
        require(not candidate.source_holds, "External prerequisites are not resolved")
        require(node["stage"] != "accept", "Only the coordinator can accept")
        for path in node.get("owns", []):
            relative(cp.evidence.root, path)
        profile = state["graph"]["agents"][agent_key(node)]["profile"]
        check_capabilities(state["config"]["profiles"][profile], node)
        require(key in cp.ready, "Dependencies not complete")
        if reference := node.get("diagnosis_for"):
            origin = cp.nodes[reference["node_id"]]
            require(
                escalation.unresolved_symptom(state, origin) == reference
                and state["nodes"][origin["id"]]["report"]["files"]
                == snapshot(cp.evidence.root, state["graph"]["tasks"][node["task"]]["scope"]),
                "The investigation's original symptom or inputs changed",
            )
        if node["stage"] == "review":
            for parent in execution_graph(cp.nodes).ancestors(key):
                predecessor = cp.nodes[parent]
                if predecessor["stage"] == "verify" and predecessor["task"] == node["task"]:
                    cp.evidence.check_engine_verification(state, predecessor)
        cp.evidence.check_sources(state, state["graph"]["tasks"][node["task"]])
        acceptance_guard(escalation.guard, state, node["task"], profile, key)
        dispatch.repair_reservation(state, node)
        resource_pool = pool(state["config"], profile)
        check_contention(state, cp.nodes, node, has_active_commands=cp.commands)
        if not state.get("isolated_workers"):
            available = cp.evidence.worker_pool_available(
                resource_pool, state["config"]["_limits"][resource_pool], next_ticket(state, key)
            )
            require(available or cp.enqueue_assignment, "QUEUED_CAPACITY")
        session = state["sessions"].get(agent_key(node))
        return Eligible(
            key,
            profile,
            resource_pool,
            state["config"]["profiles"][profile]["runner"],
            session["handle"] if session else None,
        )
    except Invalid as exc:
        return Hold(key, str(exc))


def verification_gate(candidate: Candidate, cp: Checkpoint) -> Verify | Hold | Observe:
    node = candidate.node
    key = node["id"]
    status = candidate.dispatch["status"]
    if key in cp.complete:
        return Observe(key)
    if status != "pending" and status != "running":
        result = candidate.dispatch.get("engine_verification")
        reason = candidate.dispatch.get("reason", "Verification requires reconciliation")
        if result is not None and result["outcome"] == "BLOCKED":
            return VerificationHold(key, reason, required="retry")
        if repair := escalation.engine_repair(cp.run, node):
            return VerificationHold(key, reason, required="correct", repair=repair)
        failures = finish_requirements.controlled_failures(cp.run, node)
        if len(failures) > 1:
            reason = (
                "Multiple approval-controlled failures require separate resolution: "
                + ", ".join(sorted(failures))
            )
        elif failures and escalation.engine_defect(cp.run, node) is None:
            receipt = next(iter(failures.values()))
            return VerificationHold(
                key, reason, required="resume-approved", approval=receipt["result"]
            )
        return Hold(key, reason, required="resolve_graph")
    try:
        cp.authorize_task(node["task"])
        pending = pending_packet_confirmations(cp.run)
        require(
            not pending,
            f"Wait for outstanding native packet delivery before running checks: {', '.join(pending)}",
        )
        require(not candidate.source_holds, "External prerequisites are not resolved")
        require(key in cp.ready, "Dependencies not complete")
        cp.evidence.check_sources(cp.run, cp.run["graph"]["tasks"][node["task"]])
        acceptance_guard(escalation.guard, cp.run, node["task"])
        if status == "pending":
            check_contention(cp.run, cp.nodes, node, has_active_commands=cp.commands)
        return Verify(key)
    except Invalid as exc:
        return Hold(key, str(exc))


def deliver(action: Literal["spawn", "continue", "prepare_acp", "run_pydantic"]) -> Handler:
    def select(e: Eligible | Hold, _: object) -> Assign | Hold:
        if isinstance(e, Hold):
            return e
        if not isinstance(e, Eligible):
            raise Invalid("Delivery needs an authorized worker")
        if (
            (action == "run_pydantic") != (e.runner == "pydantic")
            or ((action == "prepare_acp") != (e.runner == "acpx"))
            or (e.runner == "native" and (action == "continue") != (e.handle is not None))
        ):
            return Hold(e.node_id, "Delivery requires the configured adapter and session")

        return Assign(
            e.node_id,
            e.profile,
            e.pool,
            e.runner,
            None if action == "run_pydantic" else e.handle,
            action,
        )

    return select


def acceptance_gate(candidate: Candidate, cp: Checkpoint) -> Accept | Hold:
    node = candidate.node
    state, key = cp.run, node["id"]
    try:
        cp.authorize_task(node["task"])
        require(
            candidate.dispatch["status"] == "pending" and node["stage"] == "accept",
            "Invalid acceptance attempt",
        )
        require(not candidate.source_holds, "External prerequisites are not resolved")
        acceptance_guard(escalation.guard, state, node["task"])
        require(not cp.commands, "Unresolved project commands")
        check_contention(state, cp.nodes, node, has_active_commands=cp.commands)
        upstream = execution_graph(cp.nodes).ancestors(key)
        require(upstream <= cp.complete, "Required work not done")
        task = state["graph"]["tasks"][node["task"]]
        cp.evidence.check_sources(state, task)
        api = set(state["config"]["_project"]["data"].get("public_contracts", {})) & set(
            task["scope"]
        )
        if any(
            state["contract_baseline"].get(path) != value
            for path, value in snapshot(cp.evidence.root, sorted(api)).items()
        ):
            require(
                any(
                    cp.nodes[p]["task"] == node["task"] and cp.nodes[p]["stage"] == "review"
                    for p in upstream
                ),
                "Changed public contract requires independent Judge review",
            )
        for predecessor in upstream:
            prior = cp.nodes[predecessor]
            if prior["task"] != node["task"]:
                continue
            report = state["nodes"][predecessor].get("report")
            if prior["stage"] == "verify" and "diagnostic_probe_for" not in prior:
                cp.evidence.check_engine_verification(state, prior)
            if prior["stage"] == "review":
                if report is None:
                    raise Invalid(f"Missing verification report: {predecessor}")
                cp.evidence.check_current_verification(
                    state, prior, report, "Evidence invalidated by later write"
                )
            check_generated(
                cp.evidence.root, state, predecessor, report["checks"] if report else []
            )
        acceptance_guard(
            review_findings.gate,
            state,
            node["task"],
            snapshot(cp.evidence.root, task["scope"]),
            state["graph"]["sources"][task["source"]]["hash"],
        )
        return Accept(key, task)
    except Invalid as exc:
        return Hold(key, str(exc))


def reconcile_transport(candidate: Candidate, cp: Checkpoint) -> Hold:
    return Hold(candidate.node["id"], "Reconcile actual transport ownership before retry")


@dataclass(frozen=True)
class BlockedAttempt:
    node: Node
    dispatch: Dispatch
    report: Report | None
    reason: str
    stopped: bool
    available: bool
    targets: tuple[RepairTarget, ...]
    unresolved_symptom: bool


def correction_gate(candidate: Candidate, cp: Checkpoint) -> BlockedAttempt:
    node, dispatch = candidate.node, candidate.dispatch
    report = dispatch.get("report")
    return BlockedAttempt(
        node,
        dispatch,
        report,
        report["stage_result"] if report else "Blocked",
        node["task"] in cp.run.get("escalation_stops", {}),
        not (cp.active or cp.commands or cp.run.get("pause_reason") or cp.run_blocker),
        repair_targets(cp.run, node),
        escalation.unresolved_symptom(cp.run, node) is not None,
    )


def correction_action(action: str, next_role: str | None = None) -> Handler:
    def offer(item: BlockedAttempt, _: object) -> Hold:
        report = item.report
        allowed = {
            "resume-task": item.stopped,
            "resume-approved": bool(report and report.get("approval_request")),
            "reintake": bool(report and report.get("observed_source_drift")),
            "revise": requested_checks(item),
            "retry": not (
                item.stopped
                or requested_checks(item)
                or (
                    report
                    and (report.get("approval_request") or report.get("observed_source_drift"))
                )
            ),
        }
        if not allowed[action]:
            return Hold(
                item.node["id"],
                f"Recovery operation {action} lacks its required evidence",
                required="resolve_graph",
            )
        return Hold(
            item.node["id"],
            item.reason,
            (action,) if item.available else (),
            required=action,
            next_role=next_role,
        )

    return offer


def symptom_hold(item: BlockedAttempt, _: object) -> Hold:
    return Hold(
        item.node["id"],
        "The witnessed symptom needs its bound BugHunter diagnosis",
        required="diagnosis",
    )


def diagnose_failed_attempt(item: BlockedAttempt, state: Checkpoint) -> Hold:
    if item.unresolved_symptom:
        return symptom_hold(item, state)
    if item.dispatch.get("role") == "verifier" and item.report is not None:
        if item.report["outcome"] == "BLOCKED":
            return Hold(item.node["id"], item.reason, required="verifier_evidence")
        if not item.targets:
            return Hold(
                item.node["id"],
                "Identify the assignment responsible for the confirmed Verifier defect",
                required="repair_owner",
            )
    targets = item.targets if item.available else ()
    return Hold(
        item.node["id"], item.reason, tuple(dict.fromkeys(t["action"] for t in targets)), targets
    )


def wait_source_prerequisite(candidate: Candidate, cp: Checkpoint) -> Hold:
    try:
        cp.authorize()
    except Invalid as exc:
        return Hold(candidate.node["id"], str(exc))
    return Hold(
        candidate.node["id"],
        "External prerequisite: " + ", ".join(candidate.source_holds),
        ("resume-task",),
        required="resume-task",
    )


def observe_attempt(candidate: Candidate, cp: Checkpoint) -> Observe:
    return Observe(candidate.node["id"])


def wait(item: Hold, _: object) -> Hold:
    return item


def requested_checks(b: BlockedAttempt) -> bool:
    report = b.report
    return bool(
        report
        and report["terminal"]
        and report["outcome"] == "BLOCKED"
        and report["stage_result"] == "CHECKS_REQUESTED"
        and b.dispatch.get("role") == "judge"
        and b.node["stage"] == "review"
    )


def routing_operations() -> Operations:
    review = review_graph.operations()
    return Operations(
        actions={
            **review.actions,
            "prepare_final_review": prepare_final_review,
            "embedded_review": embedded_review,
            "final_review_delivery": final_review_delivery,
            "verification_gate": verification_gate,
            "assignment_gate": assignment_gate,
            "acceptance_gate": acceptance_gate,
            "correction_gate": correction_gate,
            "observe_attempt": observe_attempt,
            "wait_source_prerequisite": wait_source_prerequisite,
            "reconcile_transport": reconcile_transport,
            "wait": wait,
            "prepare_acp": deliver("prepare_acp"),
            "run_pydantic": deliver("run_pydantic"),
            "continue_native": deliver("continue"),
            "spawn_native": deliver("spawn"),
            "wait_approval": correction_action("resume-approved", "owner"),
            "wait_owner": correction_action("resume-task"),
            "reintake": correction_action("reintake"),
            "request_checks": correction_action("revise", "engine"),
            "retry": correction_action("retry"),
            "diagnose_failure": diagnose_failed_attempt,
            "request_diagnosis": symptom_hold,
        },
        decisions={
            **review.decisions,
            "review_invocation": {"standalone": lambda _: False, "embedded": lambda _: True},
            "final_review_launch": {
                "auto": lambda route: route.launch == "auto",
                "manual": lambda route: route.launch == "manual",
                "disabled": lambda route: route.launch == "disabled",
            },
            "attempt": {
                "verification": lambda c: c.node["stage"] == "verify",
                "unknown": lambda c: c.dispatch["status"] == "unknown",
                "blocked": lambda c: c.dispatch["status"] == "blocked",
                "started": lambda c: c.dispatch["status"] != "pending",
                "verifier": lambda c: c.dispatch["status"] == "pending" and c.final_verifier,
                "prerequisite": lambda c: bool(c.source_holds),
                "acceptance": lambda c: c.node["stage"] == "accept",
                "pending": lambda c: c.dispatch["status"] == "pending",
            },
            "delivery": {
                "held": lambda e: isinstance(e, Hold),
                "acp": lambda e: isinstance(e, Eligible) and e.runner == "acpx",
                "pydantic": lambda e: isinstance(e, Eligible) and e.runner == "pydantic",
                "bound": lambda e: (
                    isinstance(e, Eligible) and e.runner == "native" and e.handle is not None
                ),
                "native": lambda e: isinstance(e, Eligible) and e.runner == "native",
            },
            "blocked_attempt": {
                "approval": lambda b: (
                    b.report is not None and b.report["stage_result"] == "APPROVAL_REQUIRED"
                ),
                "stopped": lambda b: b.stopped,
                "source_drift": lambda b: bool(b.report and b.report.get("observed_source_drift")),
                "requested_checks": requested_checks,
                "unknown_cause": lambda b: b.unresolved_symptom,
                "terminal_worker": lambda b: bool(
                    b.report
                    and b.report["terminal"]
                    and b.dispatch.get("role") in {"implementer", "judge", "verifier"}
                ),
                "blocked": lambda _: True,
            },
        },
        inputs={
            **review.inputs,
            "prepare_final_review": Candidate,
            **dict.fromkeys(
                (
                    "review_invocation",
                    "final_review_launch",
                    "embedded_review",
                    "final_review_delivery",
                ),
                ReviewRoute,
            ),
            "verification_gate": Candidate,
            **dict.fromkeys(
                (
                    "attempt",
                    "assignment_gate",
                    "acceptance_gate",
                    "correction_gate",
                    "observe_attempt",
                    "reconcile_transport",
                    "wait_source_prerequisite",
                ),
                Candidate,
            ),
            **dict.fromkeys(
                (
                    "blocked_attempt",
                    "wait_approval",
                    "wait_owner",
                    "reintake",
                    "request_checks",
                    "diagnose_failure",
                    "retry",
                    "request_diagnosis",
                ),
                BlockedAttempt,
            ),
            **dict.fromkeys(
                ("delivery", "prepare_acp", "run_pydantic", "continue_native", "spawn_native"),
                (Eligible, Hold),
            ),
            "wait": Hold,
        },
        record=Checkpoint.record_path,
        hold=lambda c, reason: Hold(c.node["id"], reason, required="resolve_graph"),
    )


@lru_cache(maxsize=16)
def _compile(documents: tuple[tuple[str, str], ...]) -> Program:
    definitions = dict(documents)
    operations = routing_operations()
    if "prepare_review" not in parse("implement", definitions["implement"]).nodes:
        operations = replace(
            operations,
            decisions={
                **operations.decisions,
                "attempt": {
                    k: v for k, v in operations.decisions["attempt"].items() if k != "verifier"
                },
            },
        )
    return compile_program("implement", definitions, operations)


def orchestrator_graph(documents: dict[str, str]) -> Program:
    return _compile(tuple(sorted(documents.items())))
