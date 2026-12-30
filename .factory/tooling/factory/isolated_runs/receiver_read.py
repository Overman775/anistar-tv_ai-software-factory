"""Read the bound Implement run and its finite observation."""

import math
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from factory.contracts.admission import WorkerBinding, WorkerEvidence, WorkerScope
from factory.contracts.runs import (
    FACT_PAGE_BYTES,
    FACT_PAGE_LIMIT,
    FactPage,
    FactSource,
    LedgerFact,
    ledger_fields,
    ledger_source_id,
)
from factory.database.provider import current_database
from factory.database.sqlite.workflow_db import DATABASE, read_only
from factory.environment import settings, use_environment
from factory.isolated_runs.binding import (
    CONTROL,
    Binding,
    Lease,
    pilot_binding,
    programmatic,
    read_binding,
    runtime_fingerprint,
    worker_ticket,
)
from factory.isolated_runs.contracts import (
    JournalStatus,
    NodeStatus,
    PilotQuestionView,
    Question,
    Result,
)
from factory.isolated_runs.receiver_records import (
    EXECUTION_ID,
    RECEIPT_ID,
    CommandProgress,
    Observation,
    ObservationView,
    Process,
    RoleRoute,
    StartReceipt,
)
from factory.runtime.commands.evidence import active_commands
from factory.runtime.contracts import LedgerEvent, PilotQuestion, State, agent_key
from factory.runtime.scheduling.claim_policy import assignment_ticket, waiting_tasks
from factory.runtime.scheduling.run_sessions import question_is_current
from factory.runtime.transport.streams import ProviderPause, current_provider_pause_observation
from factory.runtime.workflow_core import graph_identity, require

if TYPE_CHECKING:
    from factory.runtime.implement_runtime import AttemptAddress

_PROGRESS_EVENTS = {
    "accepted",
    "archived",
    "bound",
    "check_finished",
    "check_process",
    "check_returned",
    "correction_decided",
    "created",
    "finished",
    "isolated_answer",
    "isolated_question",
    "packet_confirmed",
    "pilot_answer_accepted",
    "pilot_question",
    "pilot_task_answer_recorded",
    "report_submitted",
    "reserved",
}
_ROUTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_PRIVATE_PREFIXES = ("sk-", "sk_", "ghp_", "github_pat_", "xoxb-", "xoxp-")
_UTC_LIMIT = 253402300800.0


class FactProjectionLimit(ValueError):
    """A single Ledger fact cannot fit in a bounded page."""


def journal(root: Path, binding: Binding) -> State | None:
    database = current_database()
    root = root.resolve()
    with read_only():
        try:
            journal = database.runs.get_current(root)
        except FileNotFoundError:
            try:
                journal = database.history.archived_state(root, binding.run_id)
            except FileNotFoundError:
                return None
    require(journal["run_id"] == binding.run_id, "Journal does not belong to the isolated run")
    return journal


def result_from_state(state: State) -> Result | None:
    if state["status"] == "active":
        return None
    reason = state.get("summary", "Implement closed")
    if state["status"] == "completed":
        accepted = state.get("isolated_accepted_sha")
        require(accepted, "Completed isolated Implement lacks an accepted SHA")
        return Result(outcome="completed", reason=reason, accepted_sha=accepted)
    if "isolated_failure" in state:
        return Result(outcome="failed", reason=state["isolated_failure"])
    return Result(outcome="cancelled", reason=reason)


def read_process(directory: Path, name: str) -> Process | None:
    file = directory / f"{name}.pid"
    return Process.model_validate_json(file.read_bytes()) if file.is_file() else None


def process_started(pid: int) -> str | None:
    if Path("/proc/self/stat").is_file():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        fields = stat.rsplit(")", 1)[1].split()
        return None if fields[0] in {"Z", "X"} else fields[19]
    identity = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    return identity.stdout.strip() or None


def process_status(directory: Path, name: str) -> str:
    return captured_process_status(read_process(directory, name))


def captured_process_status(process: Process | None) -> str:
    if process is None:
        return "unstarted"
    started = process_started(process.pid)
    return "alive" if started == process.started else "unknown" if started else "exited"


def start_receipt(directory: Path) -> StartReceipt | None:
    path = directory / "start-receipt.json"
    return StartReceipt.model_validate_json(path.read_bytes()) if path.is_file() else None


def _active_commands(root: Path, state: State) -> list[CommandProgress]:
    if state["status"] != "active":
        return []
    active = []
    for execution_id, receipt in sorted(active_commands(state).items()):
        owner = receipt.get("owner")
        dispatch = state["nodes"].get(receipt["node_id"])
        if (
            not EXECUTION_ID.fullmatch(execution_id)
            or owner is None
            or owner["execution_id"] != execution_id
            or receipt["run_id"] != state["run_id"]
            or "process_facts" in receipt
            or "ended_at" in receipt
            or dispatch is None
            or dispatch["status"] != "running"
            or dispatch.get("dispatch_id") != receipt["dispatch_id"]
        ):
            continue
        stage: str = "composite" if receipt.get("composite_stages") else receipt["spec"]["kind"]
        from factory.runtime import command_worker

        timing = command_worker.active_timing(root, execution_id, receipt)
        if timing is None or not math.isfinite(timing[1]) or _route_name(timing[0]) is None:
            active.append(CommandProgress(execution_id=execution_id, stage=stage))
        else:
            stage, remaining = timing
            active.append(
                CommandProgress(
                    execution_id=execution_id,
                    stage=stage,
                    remaining_seconds=remaining,
                    overdue=remaining < 0,
                )
            )
    return active


def _route_name(value: str | None) -> str | None:
    if value and _ROUTE_NAME.fullmatch(value) and not value.lower().startswith(_PRIVATE_PREFIXES):
        return value
    return None


def _model_id(value: str | None) -> str | None:
    if value and len(value) <= 96 and all(_route_name(part) for part in value.split("/")):
        return value
    return None


def _role_routes(root: Path, state: State) -> list[RoleRoute]:
    if state["status"] != "active":
        return []
    bound_models = {
        (event.get("node"), event.get("dispatch_id"), event.get("handle")): event.get("model")
        for event in state["events"]
        if event["event"] == "bound" and event.get("handle")
    }
    config = state["config"]
    routes = []
    for node_id, dispatch in sorted(state["nodes"].items()):
        dispatch_id = dispatch.get("dispatch_id", "")
        if dispatch["status"] not in {
            "reserved",
            "running",
            "unknown",
        } or not RECEIPT_ID.fullmatch(dispatch_id):
            continue
        profile_id = dispatch.get("profile", "")
        profile = config["profiles"].get(profile_id)
        model = config["models"].get(profile["model"]) if profile else None
        runner = profile.get("runner") if profile else None
        confirmed = bound_models.get((node_id, dispatch_id, dispatch.get("handle")))
        if runner == "pydantic":
            from factory.runtime.observability.usage import DirectRequest

            confirmed = next(
                (
                    measurement.receipt.provider + "/" + measurement.receipt.model
                    for event in state["events"]
                    if event.get("dispatch_id") == dispatch_id
                    for raw in event.get("pydantic_requests", [])
                    if (measurement := DirectRequest.model_validate(raw)).status == "ok"
                    and measurement.receipt.model
                    and measurement.receipt.provider
                    and model
                    and model["id"]
                    == measurement.receipt.provider + "/" + measurement.receipt.model
                    and measurement.receipt.session == dispatch.get("handle")
                ),
                None,
            )
        provider_pause = None
        provider_pause_ended = False
        if profile and runner == "acpx" and profile.get("harness") == "opencode":
            evidence = current_provider_pause_observation(root, state, dispatch_id)
            provider_pause_ended = evidence.ended
            if (pause := evidence.pause) is not None:
                resume_after = pause["resume_after"]
                provider_pause = ProviderPause(
                    kind=pause["kind"],
                    resume_after=resume_after
                    if resume_after is not None and 0 <= resume_after < _UTC_LIMIT
                    else None,
                )
        routes.append(
            RoleRoute(
                dispatch_id=dispatch_id,
                role=_route_name(dispatch.get("role")),
                profile=_route_name(profile_id),
                requested_model=_model_id(model.get("id")) if model else None,
                requested_runner=runner,
                requested_provider=model["id"].partition("/")[0]
                if runner == "pydantic" and model and model["id"]
                else None,
                requested_connection=_route_name(profile.get("connection")) if profile else None,
                confirmed_model=_model_id(confirmed),
                confirmed_provider=confirmed.partition("/")[0]
                if runner == "pydantic" and confirmed
                else None,
                confirmed_runner="pydantic"
                if runner == "pydantic" and confirmed
                else ("acpx" if provider_pause or provider_pause_ended else None),
                provider_pause=provider_pause,
                provider_pause_ended=provider_pause_ended,
            )
        )
    return routes


def _held_question_tickets(state: State) -> set[str]:
    held_tasks = waiting_tasks(state) | state.get("escalation_stops", {}).keys()
    return {
        assignment_ticket(
            state["run_id"],
            state["revision"],
            node["id"],
            state["nodes"][node["id"]]["attempt"] + 1,
        )
        for node in state["graph"]["nodes"]
        if node["task"] in held_tasks and state["nodes"][node["id"]]["status"] == "pending"
    }


def project_ledger_fact(run_id: str, index: int, event: LedgerEvent) -> LedgerFact:
    kind = event["event"]
    return LedgerFact(
        source_id=ledger_source_id(run_id, index),
        kind=kind,
        data={key: value for key, value in event.items() if key in ledger_fields(kind)},
    )


def project_fact_page(state: State, start: int, *, limit: int = FACT_PAGE_LIMIT) -> FactPage:
    """Project only the requested range of one already read journal."""
    events = state["events"]
    head = len(events)
    require(type(start) is int and 0 <= start <= head, "Invalid Ledger fact start")
    require(type(limit) is int and 0 < limit <= FACT_PAGE_LIMIT, "Invalid Ledger fact limit")
    return project_fact_slice(state["run_id"], start, head, events[start : start + limit])


def project_fact_slice(
    run_id: str, start: int, head: int, events: Sequence[LedgerEvent]
) -> FactPage:
    """Use EVENTS' projection and envelope budget for either source cut."""
    size = len(f'{{"start":{start},"head":{head},"facts":[]}}')
    facts: list[LedgerFact] = []
    for index, event in enumerate(events, start=start):
        fact = project_ledger_fact(run_id, index, event)
        next_size = size + bool(facts) + len(fact.model_dump_json().encode())
        if next_size > FACT_PAGE_BYTES:
            if not facts:
                raise FactProjectionLimit("Ledger fact exceeds its byte limit")
            break
        facts.append(fact)
        size = next_size
    return FactPage(start=start, head=head, facts=tuple(facts))


def read_fact_page(
    directory: Path, source: FactSource, start: int, *, limit: int = FACT_PAGE_LIMIT
) -> FactPage | None:
    """Read inside the existing receiver scope after the route verifies the resource."""
    binding = read_binding(directory)
    validate_fact_source(binding, source)
    scope = binding.worker_scope
    if binding.opensandbox or binding.mode == "container" and scope is not None:
        require(
            source.start_attempt_id is not None
            and start_receipt(directory)
            == StartReceipt(
                run_id=binding.run_id,
                resource_id=source.resource_id,
                start_attempt_id=source.start_attempt_id,
            ),
            "Ledger page awaits confirmation of the original Runtime start",
        )
    state = journal(Path(binding.workspace), binding)
    require(read_binding(directory) == binding, "Ledger page Runtime binding changed")
    if state is None:
        require(type(start) is int and start == 0, "Previously observed Ledger is unavailable")
        return None
    return project_fact_page(state, start, limit=limit)


def validate_fact_source(binding: Binding, source: FactSource) -> None:
    """Compare the Control-attested request to every locally recorded identity."""
    scope = binding.worker_scope
    require(
        source.address.run_id == binding.run_id
        and source.generation == (binding.local_generation or binding.detached_runtime_sha256)
        and (binding.resource_id is None or binding.resource_id == source.resource_id)
        and (binding.mode == "container" or binding.workspace == source.resource_id)
        and (
            scope is None
            or (scope.address, scope.resource_id, scope.start_attempt_id)
            == (source.address, source.resource_id, source.start_attempt_id)
        ),
        "Ledger page belongs to another Runtime binding",
    )
    if not binding.opensandbox or scope is not None:
        require(
            (scope.start_attempt_id if scope else binding.start_attempt_id)
            == source.start_attempt_id,
            "Ledger page belongs to another Runtime attempt",
        )


class ObservedProcess(NamedTuple):
    process: str
    abrupt_exit: bool
    start_receipt: StartReceipt | None
    requests: tuple[Lease, ...]


def observation_process(directory: Path, binding: Binding) -> ObservedProcess:
    """Sample the receiver and immutable lease requests before reading parent state."""
    # The writer publishes PID before receipt and seals before its exit marker.
    receipt = start_receipt(directory)
    process = process_status(directory, "receiver")
    exited = (directory / "receiver.exited").is_file()
    paths = sorted((directory / "leases").glob("*.request"))
    if binding.mode == "worktree" and binding.local_generation is not None:
        # Keep the order in which the receiver queued them.
        paths.sort(key=lambda path: path.lstat().st_mtime_ns)
    requests = []
    for path in paths:
        require(not path.is_symlink(), "Unsafe worker request")
        request = Lease.model_validate_json(path.read_bytes())
        require(request.dispatch == path.stem, "Worker request dispatch changed")
        requests.append(request)
    return ObservedProcess(
        "exited" if exited else process,
        not exited and process == "exited",
        receipt,
        tuple(requests),
    )


def observe_view(
    directory: Path,
    *,
    bound_closed: bool = False,
    terminal: bool = False,
    binding: Binding | None = None,
) -> ObservationView:
    """Build the finite control reply without projecting Ledger facts."""
    binding = binding if binding is not None else read_binding(directory)
    root = Path(binding.workspace)
    receiver = observation_process(directory, binding)
    if bound_closed or terminal:
        from factory.database.sqlite.isolated_run_history import finite_observation_state

        state = finite_observation_state(root, binding.run_id, terminal=terminal)
    else:
        state = journal(root, binding)
    return observation_view(directory, binding, state, receiver=receiver)


def observe(directory: Path) -> Observation:
    binding = read_binding(directory)
    receiver = observation_process(directory, binding)
    state = journal(Path(binding.workspace), binding)
    view = observation_view(directory, binding, state, receiver=receiver)
    events = state["events"] if state is not None else ()
    return Observation(
        **dict(view),
        facts=[
            project_ledger_fact(binding.run_id, index, event).model_dump()
            for index, event in enumerate(events)
        ],
    )


def _pilot_question_view(state: State, question: PilotQuestion) -> PilotQuestionView:
    return PilotQuestionView(
        id=question["id"],
        text=question["text"],
        task_id=question.get("task_id"),
        node_id=question["node_id"],
        waiting_generation=question.get("waiting_generation"),
        purpose="final-failure" if question["final_failure"] else "choice",
        dispatch_id=question["dispatch_id"],
        epoch=question["epoch"],
        delivery="closed"
        if question["delivery"] in {"open", "saved"} and not question_is_current(state, question)
        else question["delivery"],
        command_id=question.get("command_id"),
        opened_at=question.get("opened_at"),
    )


def observation_view(
    directory: Path,
    binding: Binding,
    state: State | None,
    *,
    receiver: ObservedProcess,
) -> ObservationView:
    root = Path(binding.workspace)
    leases = directory / "leases"
    requests = (
        receiver.requests
        if binding.resource_id is not None or binding.worker_scope is not None
        else ()
    )
    observation = ObservationView(
        run_id=binding.run_id,
        process=receiver.process,
        abrupt_exit=receiver.abrupt_exit,
        start_receipt=receiver.start_receipt,
        worker_scope=binding.worker_scope,
        stop_applied=(directory / "stop.json").is_file(),
        worker_requests=[
            request
            for request in requests
            if binding.worker_scope is None
            or not (leases / f"{request.dispatch}.granted").is_file()
        ],
    )
    if state is None:
        return observation
    raw_question = state.get("isolated_question")
    held_tickets = _held_question_tickets(state)
    question_order = {
        event.get("request_id"): index
        for index, event in enumerate(state["events"])
        if event["event"] == "pilot_question"
    }
    pilot = programmatic(binding)
    worker_starts = {"packet_confirmed", "bound"} if pilot else {"packet_confirmed"}
    first_worker_at = next(
        (event["at"] for event in state["events"] if event["event"] in worker_starts), None
    )
    progress = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] in _PROGRESS_EVENTS and 0 <= event["at"] < _UTC_LIMIT
        ),
        None,
    )
    with use_environment({**settings(), CONTROL: str(directory)}):
        active = _active_commands(root, state)
        evidence = (
            _pilot_worker_evidence(
                state, binding.worker_scope, requests, stopped=observation.stop_applied
            )
            + managed_review_evidence(root, state, binding.worker_scope, requests)
            if binding.worker_scope is not None
            else []
        )
    # Native task workers bind through the registry under the launch lock.
    # Only the other transports wait for a separate confirmation file.
    native_task_dispatches = {request.dispatch for request in requests if request.task_copy}
    return ObservationView(
        run_id=binding.run_id,
        process=observation.process,
        abrupt_exit=observation.abrupt_exit,
        start_receipt=observation.start_receipt,
        worker_requests=[
            request
            for request in observation.worker_requests
            if request.dispatch not in held_tickets
        ],
        held_worker_requests=[
            request.dispatch for request in requests if request.dispatch in held_tickets
        ],
        worker_scope=observation.worker_scope,
        worker_evidence=evidence,
        worker_confirmations_pending=[
            item.ticket.dispatch_id
            for item in evidence
            if item.status == "active"
            and item.binding is not None
            and item.ticket.dispatch_id not in native_task_dispatches
            and not (leases / f"{item.ticket.dispatch_id}.bound").is_file()
        ],
        stop_applied=observation.stop_applied,
        journal=DATABASE,
        result=result_from_state(state),
        question=Question.model_validate(raw_question) if raw_question is not None else None,
        questions=[
            _pilot_question_view(state, question)
            for question in sorted(
                state.get("pilot_questions", {}).values(),
                key=lambda item: question_order.get(item["id"], len(state["events"])),
            )
        ],
        first_worker_at=first_worker_at,
        last_event=progress["event"] if progress else None,
        last_progress_at=progress["at"] if progress else None,
        active_commands=active,
        role_routes=_role_routes(root, state),
        journal_status=JournalStatus(
            revision=state["revision"],
            status=state["status"],
            nodes={
                node: NodeStatus(
                    status=attempt["status"],
                    attempt=attempt["attempt"],
                    dispatch_id=attempt.get("dispatch_id"),
                )
                for node, attempt in state["nodes"].items()
            },
            answers=state.get("isolated_answers", {}),
        ),
        unresolved_nodes=[
            node
            for node, attempt in state["nodes"].items()
            if attempt["status"] in {"blocked", "unknown"}
        ],
        obsolete_workers=obsolete_worker_requests(directory, state, receiver.requests),
        settled_workers=[
            *settled_review_workers(directory, binding, receiver.requests),
            *(pilot_settled_workers(state) if pilot else []),
            *[
                event["dispatch_id"]
                for event in state["events"]
                if "dispatch_id" in event
                and not pilot
                and (
                    event["event"] == "finished"
                    or event["event"] == "reconciled"
                    and event.get("status") == "blocked"
                )
            ],
        ],
    )


def unbound_create_address(state: State, node_id: str) -> AttemptAddress | None:
    attempt = state["nodes"][node_id]
    dispatch_id = attempt.get("dispatch_id")
    if not dispatch_id or attempt.get("handle") or attempt.get("prompt_submitted"):
        return None
    intents = [
        event
        for event in state["events"]
        if event.get("dispatch_id") == dispatch_id
        and (
            event["event"] == "bound"
            or (
                event["event"] == "transport_requested"
                and event.get("operation") in {"create", "prompt"}
            )
        )
    ]
    if len(intents) != 1:
        return None
    (intent,) = intents
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    agent = agent_key(node)
    generation = state.get("epochs", {}).get(agent, 0)
    run_id = state["run_id"]
    session = f"{run_id}-{agent}-e{generation}"
    operation_key = graph_identity([run_id, dispatch_id, "create"])
    if (
        intent["event"] != "transport_requested"
        or intent.get("operation") != "create"
        or intent.get("node") != node_id
        or intent.get("session") != session
        or intent.get("operation_key") != operation_key
    ):
        return None
    # This is the supervisor's requested address. It is not a bound Runtime handle.
    from factory.runtime.implement_runtime import AttemptAddress

    return AttemptAddress(run_id, node_id, dispatch_id, operation_key, session, generation)


def pilot_cessation_events(state: State) -> dict[str, LedgerEvent]:
    settled: dict[str, LedgerEvent] = {}
    for event_index, event in enumerate(state["events"]):
        if (
            event["event"] != "pilot_worker_stopped"
            or event.get("status") not in {"not_created", "effects_stopped"}
            or not event.get("evidence")
            or not event.get("dispatch_id")
            or not event.get("operation_key")
            or event.get("generation") is None
        ):
            continue
        dispatch_id = event["dispatch_id"]
        reservations = [
            (index, item)
            for index, item in enumerate(state["events"][:event_index])
            if item["event"] == "reserved" and item.get("dispatch_id") == dispatch_id
        ]
        if len(reservations) != 1 or reservations[0][1].get("node") != event.get("node"):
            continue
        reservation_index, _ = reservations[0]
        historical_graph = next(
            (
                item["previous_graph"]
                for item in state["events"][reservation_index + 1 :]
                if item.get("previous_graph") is not None
            ),
            state["graph"],
        )
        requested = any(
            request["event"] == "transport_requested"
            and request.get("dispatch_id") == dispatch_id
            and request.get("operation_key") == event["operation_key"]
            and request.get("node") == event.get("node")
            and (event.get("handle") is None or request.get("session") == event["handle"])
            and request.get("operation") in {"create", "prompt"}
            and request["operation_key"]
            == graph_identity([state["run_id"], dispatch_id, request["operation"]])
            for request in state["events"][reservation_index + 1 : event_index]
        )
        if event["status"] == "not_created" and not requested:
            requested = (
                event["operation_key"] == graph_identity([state["run_id"], dispatch_id, "create"])
                and any(
                    item["event"] == "reserved"
                    and item.get("dispatch_id") == dispatch_id
                    and item.get("node") == event.get("node")
                    for item in state["events"]
                )
                and not any(
                    item["event"] == "transport_requested"
                    and item.get("dispatch_id") == dispatch_id
                    and item.get("operation") in {"create", "prompt"}
                    for item in state["events"]
                )
            )
        bindings = [
            item
            for item in state["events"][reservation_index + 1 : event_index]
            if item["event"] == "bound"
            and item.get("dispatch_id") == dispatch_id
            and item.get("node") == event.get("node")
        ]
        handle = event.get("handle")
        bound = len(bindings) <= 1 and handle == (bindings[0].get("handle") if bindings else None)
        node = next(
            (item for item in historical_graph["nodes"] if item["id"] == event.get("node")), None
        )
        if node is None:
            continue
        generation = event["generation"]
        if handle is not None:
            bound = bound and handle == f"{state['run_id']}-{agent_key(node)}-e{generation}"
        else:
            current_node = next(
                (item for item in state["graph"]["nodes"] if item["id"] == node["id"]), None
            )
            attempt = state["nodes"].get(node["id"])
            bound = bool(
                bound
                and current_node
                and agent_key(current_node) == agent_key(node)
                and attempt
                and attempt.get("dispatch_id") == dispatch_id
                and state.get("epochs", {}).get(agent_key(node), 0) == generation
            )
        if event["status"] == "not_created" and bindings:
            bound = False
        if event["status"] == "effects_stopped" and handle is None:
            create = unbound_create_address(state, node["id"])
            bound = bool(bound and create and event.get("session") == create.handle)
        if requested and bound and dispatch_id not in settled:
            settled[dispatch_id] = event
    return settled


def pilot_settled_workers(state: State) -> list[str]:
    return list(pilot_cessation_events(state))


def _pilot_worker_evidence(
    state: State, scope: WorkerScope, leases: Sequence[Lease], *, stopped: bool
) -> list[WorkerEvidence]:
    settled = pilot_cessation_events(state)
    requests = {lease.dispatch: lease for lease in leases}
    bound = {
        event["dispatch_id"]: event["handle"]
        for event in state["events"]
        if event["event"] == "bound" and event.get("dispatch_id") and event.get("handle")
    }
    result = []
    reserved = set()
    for event in state["events"]:
        dispatch_id = event.get("dispatch_id")
        if event["event"] != "reserved" or dispatch_id not in requests:
            continue
        assert dispatch_id is not None
        reserved.add(dispatch_id)
        node_id = event["node"]
        attempt = state["nodes"][node_id]
        terminal = settled.get(dispatch_id)
        handle = bound.get(dispatch_id)
        binding = None
        if handle is not None:
            generation = int(handle.rsplit("-e", 1)[1])
            binding = WorkerBinding(node_id=node_id, handle=handle, generation=generation)
        ticket = worker_ticket(scope, requests[dispatch_id])
        if terminal is not None:
            result.append(
                WorkerEvidence(
                    ticket=ticket,
                    binding=binding,
                    status=(
                        "not_created" if terminal["status"] == "not_created" else "effects_stopped"
                    ),
                    operation_key=terminal["operation_key"],
                    proof_id=terminal["evidence"],
                )
            )
        else:
            active = attempt.get("dispatch_id") == dispatch_id and attempt["status"] in {
                "reserved",
                "running",
            }
            result.append(
                WorkerEvidence(
                    ticket=ticket, binding=binding, status="active" if active else "unknown"
                )
            )
    pending = {
        assignment_ticket(state["run_id"], state["revision"], node, attempt["attempt"] + 1)
        for node, attempt in state["nodes"].items()
        if attempt["status"] == "pending"
    }
    for dispatch_id, lease in requests.items():
        if (
            lease.review_id is None
            and dispatch_id not in reserved
            and (stopped or dispatch_id not in pending)
        ):
            ticket = worker_ticket(scope, lease)
            result.append(
                WorkerEvidence(
                    ticket=ticket,
                    status="not_created",
                    operation_key=graph_identity([state["run_id"], dispatch_id, "create"]),
                    proof_id=graph_identity(["unreserved", ticket.model_dump(mode="json")]),
                )
            )
    return result


def managed_review_ids(state: State) -> set[str]:
    return {
        item["review_id"]
        for item in state.get("review_bindings", {}).values()
        if item.get("review_id")
    } | {
        event["handoff"]
        for event in state["events"]
        if event["event"] == "review_linked" and event.get("handoff")
    }


def managed_review_evidence(
    root: Path, state: State, scope: WorkerScope, requests: Sequence[Lease]
) -> list[WorkerEvidence]:
    reviews = managed_review_ids(state)
    result = []
    for lease in requests:
        if lease.review_id is None:
            continue
        from factory.review.review_run import managed_review_worker

        require(lease.review_id in reviews, "Review lease belongs to another Implement graph")
        bound = managed_review_worker(root, state["run_id"], lease.review_id, lease.dispatch)
        require(bound is not None, "Review lease has no protected process attempt")
        assert bound is not None
        job, worker = bound
        ticket = worker_ticket(scope, lease)
        binding = (
            WorkerBinding(node_id=job.node, handle=worker.handle, generation=job.generation)
            if worker.handle is not None
            else None
        )
        stopped = next(
            (fact["managed_sealed"] for fact in worker.evidence if "managed_sealed" in fact), None
        )
        unstarted = next(
            (fact["managed_unstarted"] for fact in worker.evidence if "managed_unstarted" in fact),
            None,
        )
        if stopped is not None:
            result.append(
                WorkerEvidence(
                    ticket=ticket,
                    binding=binding,
                    status="effects_stopped",
                    operation_key=stopped["operation_key"],
                    proof_id=stopped["proof_id"],
                )
            )
        elif unstarted is not None:
            result.append(
                WorkerEvidence(
                    ticket=ticket,
                    status="not_created",
                    operation_key=job.operation("create"),
                    proof_id=unstarted["proof_id"],
                )
            )
        elif binding is not None:
            result.append(
                WorkerEvidence(
                    ticket=ticket,
                    binding=binding,
                    status="active" if worker.status == "running" else "unknown",
                )
            )
    return result


def obsolete_worker_requests(directory: Path, state: State, requests: Sequence[Lease]) -> list[str]:
    valid = {
        attempt["dispatch_id"]
        for attempt in state["nodes"].values()
        if attempt["status"] in {"reserved", "running", "unknown"} and "dispatch_id" in attempt
    }
    valid.update(
        assignment_ticket(state["run_id"], state["revision"], node, attempt["attempt"] + 1)
        for node, attempt in state["nodes"].items()
        if attempt["status"] == "pending"
    )
    if pilot_binding(read_binding(directory)):
        valid.update(
            request.dispatch
            for file in (directory / "leases").glob("*.granted")
            if (request := Lease.model_validate_json(file.read_bytes())).run_id == state["run_id"]
        )
    return [
        request.dispatch
        for request in requests
        if request.review_id is None
        and request.run_id == state["run_id"]
        and request.dispatch not in valid
    ]


def settled_review_workers(
    directory: Path, binding: Binding, requests: Sequence[Lease]
) -> list[str]:
    review_ids = {
        request.review_id
        for request in requests
        if request.run_id == binding.run_id
        and request.review_id is not None
        and (directory / "leases" / f"{request.dispatch}.granted").is_file()
    }
    if not review_ids:
        return []
    processes = current_database().processes
    with use_environment({**settings(), CONTROL: str(directory)}):
        return [
            attempt.dispatch
            for review_id in sorted(review_ids)
            for attempts in processes.get(
                Path(binding.workspace), review_id
            ).state.attempts.values()
            for attempt in attempts
            if attempt.status in {"done", "failed"}
        ]


def require_sandbox_start(directory: Path, binding: Binding, scope: WorkerScope) -> None:
    if binding.opensandbox or binding.detached_runtime_sha256 is not None:
        require(
            start_receipt(directory)
            == StartReceipt(
                run_id=scope.address.run_id,
                resource_id=scope.resource_id,
                start_attempt_id=scope.start_attempt_id,
            ),
            "Operation awaits the original OpenSandbox start receipt"
            if binding.opensandbox
            else "Operation awaits the original Docker start receipt",
        )


def validate_pilot_journal(state: State, binding: Binding) -> None:
    require(state["run_id"] == binding.run_id, "Pilot journal belongs to another run")
    require(
        runtime_fingerprint(state) == binding.runtime_sha256
        and state["revision"]
        == 1 + sum(event["event"] == "correction_graph" for event in state["events"]),
        "Pilot journal does not match the bound graph",
    )
