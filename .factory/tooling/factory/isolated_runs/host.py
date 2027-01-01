"""Drive the pinned host graph independently of the submitting client."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from pydantic import ValidationError

from factory.adapters.acpx_adapter import executable
from factory.contracts.admission import WorkerBinding, WorkerConfirmation, WorkerScope, WorkerTicket
from factory.contracts.runs import RunUpdate
from factory.control.admission import observe_worker
from factory.database.provider import current_database
from factory.database.sqlite import artifacts, workflow_db
from factory.database.sqlite.adapter import ArtifactPlacement, storage_file
from factory.database.sqlite.isolated_run_registry import (
    ArtifactCheckpoint,
    Registry,
    StaleCheckpoint,
)
from factory.isolated_runs.binding import (
    Lease,
    read_answer,
    read_binding,
    worker_ticket,
)
from factory.isolated_runs.contracts import (
    TIMEOUT_REASON,
    UNPROVED_RETIREMENT,
    Answer,
    AnswerExpired,
    ExpiryReceipt,
    ObserverReservation,
    ReaderRecovery,
    Result,
    Run,
    WaitReason,
    WaitSpan,
    read_graph,
)
from factory.isolated_runs.diagnostics import recover_run
from factory.isolated_runs.docker import (
    SCRATCH,
    WORKSPACE,
    Container,
    DockerAdapter,
    DockerCreateRejected,
)
from factory.isolated_runs.docker_worker_groups import DockerWorkerGroups
from factory.isolated_runs.environment import (
    Environment,
    Resource,
    SandboxLost,
    WorktreeSetupHeld,
    read_collected_artifacts,
    require_setup_support,
    sandbox_adapter,
)
from factory.isolated_runs.git_archive import verify_owner_git_base
from factory.isolated_runs.history import (
    accept_result,
    has_complete_closure,
    has_retained_git,
    open_verified_closure,
    prepare_closure,
    ready_result,
    verify_predecessor,
)
from factory.isolated_runs.hosts import ConnectionKey, HostTarget, connection_material
from factory.isolated_runs.observation_sessions import (
    LIVE_SLOTS,
    DeliveryOutcome,
    ObservationSessions,
    OpenObservation,
    RecordExecution,
    Session,
)
from factory.isolated_runs.observation_stream import ObservationError, ObservationRequest, PageFrame
from factory.isolated_runs.observation_transport import (
    ObservationRetirementUnknown,
    ObservationSession,
)
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxAccessError,
    OpenSandboxCommandError,
    OpenSandboxCreateRejected,
    OpenSandboxCreateUnsent,
    OpenSandboxPolicyError,
    OpenSandboxUnavailable,
    SandboxResource,
)
from factory.isolated_runs.probe_deadline import RESOURCE_VALIDITY as _RESOURCE_VALIDITY
from factory.isolated_runs.probe_deadline import bounded_call as _bounded_call
from factory.isolated_runs.project import (
    LAUNCHER,
    MEMORY,
    check_shared_checkout,
    config_location,
    installed_payload,
    recheck_provider,
    run_config_bytes,
)
from factory.isolated_runs.publication import publish_result
from factory.isolated_runs.receiver_prepare import (
    check_local_readiness,
    require_installed_runtime_qualification,
)
from factory.isolated_runs.receiver_records import (
    AnswerDelivery,
    Observation,
    ObservationView,
    StartReceipt,
)
from factory.isolated_runs.run_logs import record_error
from factory.isolated_runs.scheduler import Reachability, WorkSlots
from factory.isolated_runs.service import (
    CONTROL_BOOTSTRAP,
    installed_launch_environment,
    installed_launcher,
    launch_generation,
    require_installed_interpreter,
    require_owner,
)
from factory.maintenance import runtime_use
from factory.project.profile_io import bound_project_locations
from factory.runtime import teacher
from factory.runtime.contracts import agent_key, runtime_fingerprint
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.history.artifact_ref import ArtifactDeferred, ArtifactPage, ArtifactRange
from factory.runtime.implement_runtime import record_pilot_answer_locked
from factory.runtime.scheduling import teacher_dispatch
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config, load_worker_limits
from factory.runtime.workflow_core import Invalid, atomic_json, digest, lock, require

if TYPE_CHECKING:
    from factory.isolated_runs.history import TerminalPayload

_RESOURCE_INTERVAL = 2.0
_METRICS_INTERVAL = 5.0
_COMMAND_TIMEOUT = 8.0
_LIVE_TURN = 0.05
_RECONCILE_RETRY_LIMIT = 1
_HELD_TERMINAL_INPUT = "Terminal transfer retained because exact release authority is unproved"


def _started(run: Run) -> bool:
    return (
        run.reserved
        and run.finished_at is None
        and run.prepared_at is not None
        and run.started_at is not None
        and run.resource_id is not None
        and not run.lost_resource
        and (
            not (
                run.target is not None
                or run.mode == "container"
                and (run.intake is not None or run.pilot_bundle_sha256 is not None)
            )
            or run.start_confirmed
        )
    )


def _observing(run: Run) -> bool:
    return (
        _started(run)
        and not run.stop_reason
        and run.result is None
        and run.operation in {"observation", "owner", "reconciliation"}
    )


def _binding_key(run: Run) -> tuple[object, ...]:
    return (
        run.resource_id,
        run.start_attempt_id,
        run.started_at,
        run.target,
        run.copy_grant,
        run.start_confirmed,
        run.private_generation,
        run.detached_approval,
    )


@dataclass
class _LiveRun:
    binding: tuple[object, ...]
    session: Session | None = None
    route: tuple[Environment, Resource] | None = None
    verified_until: float = 0
    reconcile_at: float = 0
    sample_at: float = 0
    stop_retry_at: float = 0
    owner_retry: tuple[str, float] | None = None
    attempted_stop: bool = False
    view_after: float = 0
    interruptions: int = 0
    held: bool = False
    reader_hold: str | None = None
    inherited_pending: bool = False
    retirement_pending: bool = False
    closing: bool = False
    owner_answer: Answer | None = None
    artifact_head: int = 0
    artifact_next: int = 0
    artifact_placement: ArtifactPlacement | None = None
    deferred_artifact: int | None = None
    file_result: Future[tuple[int, bool]] | None = None
    file_turn: int = 0

    @property
    def file_backlog(self) -> bool:
        return self.artifact_head > self.artifact_next and self.deferred_artifact is None

    def owner_answer_ready(self, answer: Answer, at: float) -> bool:
        retry = self.owner_retry
        return answer != self.owner_answer and (
            retry is None or retry[0] != answer.question or at >= retry[1]
        )


@dataclass
class _LiveWork:
    sessions: ObservationSessions
    checks: WorkSlots[str, tuple[Environment, Resource]]
    metrics: WorkSlots[str, None]
    workers: WorkSlots[str, None]
    commands: WorkSlots[str, None]
    runs: dict[str, _LiveRun] = field(default_factory=dict)
    turn: int = 0
    poll_due: bool = True
    files_started: int = 0
    file_admission_open: bool = True

    def begin_observations(self, ordered: list[Run]) -> list[Run]:
        # If all slots are busy, a mid-pass release must not bypass earlier waiters.
        self.file_admission_open = self.sessions.file_capacity_available()
        waiting: list[Run] = []
        others: list[Run] = []
        for run in ordered:
            state = self.runs[run.id]
            session = state.session
            if (
                self.file_admission_open
                and session is not None
                and state.file_backlog
                and not session.file_running
                and not session.file_admission_closed
            ):
                waiting.append(run)
            elif self.poll_due or session is not None and session.frame_pending():
                others.append(run)
        # New runs join at the current grant count. Only a grant moves a waiter back.
        waiting.sort(key=lambda run: self.runs[run.id].file_turn)
        return waiting + others


class Host:
    def __init__(self, root: Path, *, open_observation: OpenObservation | None = None):
        self.root = root
        self.registry = Registry(root)
        self._verify_predecessor = partial(verify_predecessor, root)
        self._open_observation = open_observation
        self._owns_host_lock = False
        self._verified_connections: dict[ConnectionKey, str] = {}
        self._worker_groups: dict[str, DockerWorkerGroups] = {}
        self._inherited_terminal_permits: dict[str, ObserverReservation] = {}
        self._inherited_remote_observers: dict[str, Run] = {}
        self._teacher_seen: set[str] = set()
        self._teacher_job: Future[None] | None = None

    def serve(self, *, persistent: bool = False) -> None:
        self._serve_live(
            self._open_observation or self._open_runtime_observation, persistent=persistent
        )

    def _acquire_owned_session(self) -> None:
        """Capture inherited commands under the Host lock before dispatch begins."""
        self._owns_host_lock = True
        runs = self.registry.list(open_only=True)
        self._inherited_terminal_permits = {
            run.id: permit
            for run in runs
            if run.reserved
            and run.target is not None
            and (permit := run.observer_pending) is not None
            and permit.purpose == "terminal_collect"
            and permit.phase in {"observe", "produce"}
            and permit.execution_id is not None
        }
        self._inherited_remote_observers = {
            run.id: run
            for run in runs
            if run.reserved
            and (permit := run.observer_pending) is not None
            and permit.purpose == "observe"
            and (
                run.target is not None
                and permit.known_single_sandbox_command
                or run.target is None
                and run.mode == "container"
                and permit.known_single_docker_observer
            )
        }

    @asynccontextmanager
    async def _open_runtime_observation(
        self,
        resource: Resource,
        request: ObservationRequest,
        *,
        record_execution: RecordExecution,
    ) -> AsyncIterator[ObservationSession]:
        def select() -> Environment:
            run = self.registry.get(request.source.address.run_id)
            return Environment(self.root, run)

        environment = await asyncio.to_thread(select)
        async with environment.open_observation(
            resource, request, record_execution=record_execution
        ) as reader:
            yield reader

    def _serve_live(self, opener: OpenObservation, *, persistent: bool) -> None:
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]] = {}
        operations: dict[str, Future[None]] = {}
        with (
            ThreadPoolExecutor(max_workers=8, thread_name_prefix="sandbox-check") as connections,
            ThreadPoolExecutor(max_workers=8, thread_name_prefix="sandbox-run") as executor,
            WorkSlots[str, tuple[Environment, Resource]]("runtime-resource", LIVE_SLOTS) as checks,
            WorkSlots[str, None]("runtime-metrics", LIVE_SLOTS) as metrics,
            WorkSlots[str, None]("runtime-worker", LIVE_SLOTS) as workers,
            WorkSlots[str, None]("runtime-command", LIVE_SLOTS) as commands,
            ObservationSessions(
                opener,
                self.registry,
                owns_local_transport=self._owns_host_lock and self._open_observation is None,
            ) as sessions,
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)
            self._serve(connections, executor, probes, operations, persistent=persistent, live=live)

    def _service_live(
        self, live: _LiveWork, runs: list[Run], neighbors: int, now: float
    ) -> set[str]:
        observed = {run.id: run for run in runs if run.reserved}
        for run_id in live.runs.keys() | observed.keys():
            self._sync_live_run(live, run_id, observed.get(run_id))
        # Rotate turns even if a run has no frames. Due commands are offered before any page.
        ordered = [run for run in runs if run.id in live.runs and run.reserved]
        if ordered:
            offset = live.turn % len(ordered)
            ordered = ordered[offset:] + ordered[:offset]
            live.turn += 1
        answers = self.registry.live_answer_states(
            [run.id for run in ordered if run.questions and not run.stop_reason]
        )
        for run in ordered:
            self._offer_command(live, live.runs[run.id], run, now, answers.get(run.id, {}))
        for run in live.begin_observations(ordered):
            self._observation_turn(live, live.runs[run.id], run, neighbors, now)
        if live.poll_due:
            for run_id, state in list(live.runs.items()):
                self._reap_live_run(live, run_id, state, observed.get(run_id))
        return live.runs.keys() | {run.id for run in runs if _observing(run)}

    def _sync_live_run(self, live: _LiveWork, run_id: str, run: Run | None) -> None:
        state = live.runs.get(run_id)
        if (
            run is not None
            and run.observer_pending is not None
            and (
                state is None or live.poll_due and state.inherited_pending and state.session is None
            )
            and live.sessions.retire_inherited(run.observer_pending)
        ):
            run = self._settle_observer_reason(
                self.registry.get(run_id), binding=_binding_key(run), clear_retirement=True
            )
        if state is None:
            if run is not None and run.observer_pending is not None:
                if run.observer_pending.purpose == "terminal_collect":
                    return
            if run is not None and (
                run.observer_pending is not None
                or _observing(run)
                or _started(run)
                and run.stop_reason
            ):
                inherited = run.observer_pending is not None
                recovery = run.reader_recovery
                live.runs[run_id] = _LiveRun(
                    _binding_key(run),
                    file_turn=live.files_started,
                    inherited_pending=inherited,
                    held=recovery is not None,
                    reader_hold=recovery.nonce if recovery is not None else None,
                )
                if run.observer_pending is not None:
                    self._hold_retirement(run, run.observer_pending)
            return
        replaced = run is not None and state.binding != _binding_key(run)
        if replaced:
            assert run is not None
            if state.session is not None:
                state.session.fence()
            if self._live_work_idle(live, run_id):
                inherited = state.session is not None or run.observer_pending is not None
                state = _LiveRun(
                    _binding_key(run),
                    session=state.session,
                    file_turn=live.files_started,
                    inherited_pending=inherited,
                )
                live.runs[run_id] = state
        if state.session is None and run is not None:
            if run.observer_pending is not None:
                state.inherited_pending = True
            elif state.inherited_pending:
                state.inherited_pending = False
        state.closing = (
            run is None
            or not _observing(run)
            or state.binding != _binding_key(run)
            or state.inherited_pending
            and state.session is not None
        )
        if state.closing and state.session is not None:
            state.session.fence()

    @staticmethod
    def _live_work_idle(live: _LiveWork, run_id: str) -> bool:
        lanes = (live.checks, live.metrics, live.workers, live.commands)
        for lane in lanes:
            lane.take(run_id)
        return not any(lane.occupied(run_id) for lane in lanes)

    def _reap_live_run(
        self, live: _LiveWork, run_id: str, state: _LiveRun, run: Run | None
    ) -> None:
        if not state.closing:
            return
        if state.session is not None:
            if not self._close_live_reader(live, run_id, state, run):
                return
            state.inherited_pending = False
        elif run is not None and run.observer_pending is not None:
            return
        if run is not None and _started(run) and run.stop_reason and run.result is None:
            return
        if self._live_work_idle(live, run_id):
            del live.runs[run_id]

    def _offer_command(
        self, live: _LiveWork, state: _LiveRun, run: Run, now: float, answers: dict[str, str]
    ) -> None:
        if finished := live.commands.take(run.id):
            # A View may have arrived between the tick timestamp and command completion.
            state.view_after = time.monotonic()
            self._effect_result(run, finished)
            if state.attempted_stop:
                state.stop_retry_at = now + 0.5
        if run.result is not None or state.binding != _binding_key(run):
            return
        if not live.commands.available(run.id) or not self._command_due(
            run, state, answers, now=now, poll_due=live.poll_due
        ):
            return
        state.attempted_stop = False
        command = partial(self._run_live_command, state, run.id)
        live.commands.start(run.id, partial(_bounded_call, _COMMAND_TIMEOUT, command))

    @staticmethod
    def _command_due(
        run: Run, state: _LiveRun, answers: dict[str, str], *, now: float, poll_due: bool
    ) -> bool:
        if run.stop_reason:
            return now >= state.stop_retry_at
        # Stop can verify its own route. Other commands need a live route to deliver.
        if not poll_due and now >= state.verified_until:
            return False
        if run.pending_expiry:
            return poll_due
        wall_time = time.time()
        if run.question is not None:
            if run.answer is not None and run.answer.question == run.question.id:
                if state.owner_answer_ready(run.answer, now):
                    return True
            elif (
                poll_due
                and run.owner_expiry(wall_time) is not None
                and run.question.id not in run.question_expiries
            ):
                return True
        if run.questions:
            if any(q.delivery == "open" and answers.get(q.id) == "recorded" for q in run.questions):
                return True
            # Until the next View even an accepted answer can still look open.
            return poll_due and any(
                question.delivery == "open"
                and question.id not in run.question_expiries
                and answers.get(question.id) != "unknown"
                and run.worker_expiry(question, wall_time) is not None
                for question in run.questions
            )
        return False

    def _effect_result(self, run: Run, finished: Future[None]) -> None:
        try:
            finished.result()
        except StaleCheckpoint:
            pass
        except SandboxLost as exc:
            self.handle_lost(run, str(exc))
        except (OSError, ValueError) as exc:
            self.hold_tick_failure(run, exc)

    def _run_live_command(self, state: _LiveRun, run_id: str) -> None:
        run = self.registry.get(run_id)
        if state.binding != _binding_key(run) or not _started(run) or run.result is not None:
            return
        run = self.update_question_deadlines(run)
        routed = state.route if time.monotonic() < state.verified_until else None
        if run.stop_reason:
            state.attempted_stop = True
            if run.operation != "stop":
                run = self.advance(run, "stop", reason=run.stop_reason)
            environment, resource = routed or self._verify_live_resource(run)
            self.stop(run, environment, resource, verify_first=True)
            return
        if routed is None or not _observing(run):
            return
        environment, resource = routed
        if self.reconcile_question_expiry(run, environment, resource):
            return
        if environment.managed and self.registry.pending_answers(run.id):
            if isinstance(resource, Path) and environment.locations is None:
                self.apply_pilot_answers(run, environment.directory, fence_delivery=True)
            else:
                self.apply_managed_answers(run, environment, resource, fence_delivery=True)
        reply = run.answer
        if (
            reply is not None
            and run.question is not None
            and reply.question == run.question.id
            and state.owner_answer_ready(reply, time.monotonic())
        ):
            try:
                self._deliver_live_owner_answer(state, run, environment, resource)
            finally:
                if isinstance(resource, SandboxResource) and state.owner_answer != reply:
                    state.owner_retry = (reply.question, time.monotonic() + _RESOURCE_INTERVAL)

    def _deliver_live_owner_answer(
        self, state: _LiveRun, run: Run, environment: Environment, resource: Resource
    ) -> None:
        reply = run.answer
        assert reply is not None
        self.checkpoint_answer(run)
        source = environment.fact_source(resource)
        pending = run.owner_answer_delivery
        if pending is not None and pending.question_id == reply.question:
            if pending.source != source:
                self._hold_live(run, "Owner answer still belongs to its original Runtime")
                return
            if pending.confirmed:
                state.owner_answer = reply
                return
            proof = self._owner_answer_proof(run, environment, resource)
            if proof is True:
                self.registry.reconcile_owner_answer_delivery(pending, published=True)
                state.owner_answer = reply
            elif proof is False:
                self.registry.reconcile_owner_answer_delivery(pending, published=False)
            return
        pending = self.registry.begin_owner_answer_delivery(run, source)
        try:
            self.deliver_answer(run, environment, resource)
        except OSError, ValueError:
            proof = self._owner_answer_proof(run, environment, resource)
            if proof is None:
                self._hold_live(run, "Owner answer publication is unknown")
                return
            self.registry.reconcile_owner_answer_delivery(pending, published=proof)
            if proof:
                state.owner_answer = reply
        else:
            self.registry.reconcile_owner_answer_delivery(pending, published=True)
            state.owner_answer = reply

    @staticmethod
    def _owner_answer_proof(run: Run, environment: Environment, resource: Resource) -> bool | None:
        reply = run.answer
        assert reply is not None
        if (
            run.journal_status is not None
            and run.journal_status.answers.get(reply.question) == reply.text
        ):
            return True
        if isinstance(resource, SandboxResource):
            assert environment.sandbox is not None
            try:
                received = Answer.model_validate_json(
                    environment.sandbox.read_file(resource, f"{SCRATCH}/answer.json")
                )
            except OSError, ValueError:
                return None
            return True if received == reply else None
        try:
            return read_answer(environment.directory) == reply
        except OSError, ValueError:
            return None

    def _verify_live_resource(self, run: Run) -> tuple[Environment, Resource]:
        environment = Environment(self.root, run)
        resource = environment.reconcile()
        require(resource is not None, "Run environment is unavailable")
        assert resource is not None
        self.checkpoint(run)
        if isinstance(resource, Container) and environment.managed:
            self.connect_worker_groups(run, environment, resource)
        elif isinstance(resource, SandboxResource):
            self.reconcile_sandbox_resource(run, environment, resource)
        return environment, resource

    def _resume_reader(self, state: _LiveRun, run: Run, now: float) -> None:
        recovery = run.reader_recovery
        if (
            recovery is None
            or not run.reader_recovery_matches(requested=True)
            or recovery.nonce != state.reader_hold
            or state.binding != _binding_key(run)
            or state.session is not None
            or state.inherited_pending
            or state.retirement_pending
            or state.route is None
        ):
            return
        if state.route[0].run.reader_recovery != recovery:
            # A probe started before the request cannot authorize the next reader.
            state.route = None
            state.verified_until = state.reconcile_at = now
            return
        if now >= state.verified_until:
            return

        def consume(current: Run) -> Run:
            if current != run:
                raise StaleCheckpoint("Reader recovery changed before resumption")
            return current.model_copy(update={"reader_recovery": None})

        self.registry.apply(run, consume)
        state.reader_hold = None
        state.held = False
        state.interruptions = 0

    def _observation_turn(
        self, live: _LiveWork, state: _LiveRun, run: Run, neighbors: int, now: float
    ) -> None:
        if state.closing:
            return
        for lane in (live.workers, live.metrics):
            if finished := lane.take(run.id):
                self._effect_result(run, finished)
        try:
            if verified := live.checks.take(run.id):
                try:
                    state.route = verified.result()
                except SandboxLost, StaleCheckpoint:
                    raise
                except OSError, ValueError:
                    if state.reader_hold is None or not _observing(run):
                        raise
                    # Preserve the pause through a failed probe, including after a request.
                    state.route = None
                    state.verified_until = now
                    return
                state.verified_until = now + _RESOURCE_VALIDITY
            if state.reader_hold is not None and not live.checks.occupied(run.id):
                self._resume_reader(state, run, now)
            if now >= state.reconcile_at and live.checks.start(
                run.id,
                partial(
                    _bounded_call, _RESOURCE_VALIDITY, partial(self._verify_live_resource, run)
                ),
            ):
                state.reconcile_at = now + _RESOURCE_INTERVAL
            if now >= state.verified_until:
                if state.session is not None:
                    self._retire_reader(live, state, run, now)
                return
            assert state.route is not None
            environment, resource = state.route
            if (
                isinstance(resource, Container)
                and now >= state.sample_at
                and live.metrics.start(
                    run.id,
                    partial(
                        _bounded_call,
                        _RESOURCE_VALIDITY,
                        partial(self.sample_live, run, environment, resource, neighbors),
                    ),
                )
            ):
                state.sample_at = now + _METRICS_INTERVAL
            if (state.held or state.retirement_pending) and state.session is not None:
                self._retire_reader(live, state, run, now)
            elif not state.held and not state.inherited_pending and run.reader_recovery is None:
                self._receive_live(live, state, run, environment, resource, now)
        except StaleCheckpoint:
            self._retire_reader(live, state, run, now)
        except SandboxLost as exc:
            self._retire_reader(live, state, run, now)
            self.handle_lost(run, str(exc))
        except ObservationError as exc:
            self._observation_failure(run, state, exc)
            self._retire_reader(live, state, run, now)
        except (OSError, ValueError) as exc:
            if state.session is not None and isinstance(exc, (Invalid, ValidationError)):
                self._observation_failure(run, state, ObservationError("invalid"))
                self._retire_reader(live, state, run, now)
                return
            self._retire_reader(live, state, run, now)
            state.held = not isinstance(exc, OpenSandboxUnavailable)
            self.hold_tick_failure(run, exc)

    def sample_live(
        self, run: Run, environment: Environment, resource: Container, neighbors: int
    ) -> None:
        self.sample(run, environment, resource, neighbors)

    def _receive_live(
        self,
        live: _LiveWork,
        state: _LiveRun,
        run: Run,
        environment: Environment,
        resource: Resource,
        now: float,
    ) -> None:
        session = state.session
        if session is None:
            if now < state.reconcile_at and state.verified_until > now:
                source = environment.fact_source(resource)
                state.session = live.sessions.open(resource, source)
                if (
                    state.session is not None
                    and isinstance(resource, Container)
                    and run.docker_approval is None
                ):
                    # Source Docker may inspect the exec. Its first View follows that decision.
                    state.artifact_head = 0
            return
        if session.reader_done():
            self._retire_reader(live, state, run, now)
            return
        if not session.active() or session.reader_ending():
            return
        if state.file_result is not None and not session.file_running:
            try:
                self._take_file_progress(state, session)
            except OSError:
                raise ObservationError("interrupted") from None
        checkpoint = None
        try:
            pending = session.take()
            if pending is None:
                checkpoint = self._live_file_checkpoint(live, state, environment, session)
                if checkpoint is None:
                    return
                # A frame may have arrived during preflight. Consume at most one this turn.
                pending = session.take()
        except ObservationError as exc:
            self._observation_failure(run, state, exc)
            self._retire_reader(live, state, run, now)
            return
        if pending is not None:
            # One fresh generation check per frame. The observer permit and view
            # deadline are still checked inside each subsequent write transaction.
            source = environment.fact_source(resource)
            if source != session.source:
                raise StaleCheckpoint("Runtime binding changed during observation")
            frame = pending.frame
            if isinstance(frame, PageFrame):
                with session.guard():
                    facts = self.registry.fact_checkpoint(source)
                    self.registry.apply_fact_page(
                        facts,
                        source,
                        frame.payload,
                        session=nullcontext(),
                        observer=session.reservation,
                    )
            else:
                # Drain the snapshot so facts can arrive while its control effects are fenced.
                if not live.commands.occupied(run.id) and pending.received_at > state.view_after:
                    self._apply_live_view(
                        run.id,
                        environment,
                        resource,
                        session,
                        pending.received_at,
                        frame.payload.control,
                        schedule_workers=partial(live.workers.start, run.id),
                    )
                state.artifact_head = max(state.artifact_head, frame.payload.artifact_head)
                if frame.payload.control.result is not None:
                    return
        # A stale checkpoint retires this reader. Admit new work only after the frame succeeds.
        if checkpoint is None:
            checkpoint = self._live_file_checkpoint(live, state, environment, session)
        if checkpoint is not None:
            self._offer_file_collection(live, state, environment, resource, session, checkpoint)

    def _live_file_checkpoint(
        self, live: _LiveWork, state: _LiveRun, environment: Environment, session: Session
    ) -> ArtifactCheckpoint | None:
        if (
            not live.file_admission_open
            or state.file_result is not None
            or not state.file_backlog
            or session.file_admission_closed
        ):
            return None
        if not live.sessions.file_capacity_available():
            return None
        if environment.run.detached_approval is not None:
            # Backlog survives rotation. Keep the new reader's no-transfer proof until it binds.
            permit = session.reservation
            if permit.execution_id is None or (
                environment.run.docker_approval is not None and permit.docker_command_sha256 is None
            ):
                return None
        return self.registry.artifact_checkpoint(session.source)

    def _offer_file_collection(
        self,
        live: _LiveWork,
        state: _LiveRun,
        environment: Environment,
        resource: Resource,
        session: Session,
        checkpoint: ArtifactCheckpoint,
    ) -> None:
        if checkpoint.placement != state.artifact_placement:
            state.artifact_placement = checkpoint.placement
            state.artifact_next = checkpoint.next_artifact
        if not checkpoint.placement.same_file:
            state.artifact_next = checkpoint.next_artifact
        if state.artifact_head <= state.artifact_next:
            return
        window = ArtifactRange(state.artifact_next, state.artifact_head)
        completed: Future[tuple[int, bool]] = Future()
        if live.sessions.start_file(
            session,
            partial(
                self._collect_live_file,
                environment,
                resource,
                session,
                checkpoint,
                window,
                completed,
            ),
        ):
            state.file_result = completed
            live.files_started += 1
            state.file_turn = live.files_started

    @staticmethod
    def _take_file_progress(state: _LiveRun, session: Session) -> None:
        completed = state.file_result
        try:
            if completed is not None and session.file_result() and completed.done():
                position, deferred = completed.result()
                if position > state.artifact_next:
                    state.interruptions = 0
                state.artifact_next = position
                if deferred:
                    state.deferred_artifact = position
        finally:
            state.file_result = None

    async def _collect_live_file(
        self,
        environment: Environment,
        resource: Resource,
        session: Session,
        before: ArtifactCheckpoint,
        window: ArtifactRange,
        completed: Future[tuple[int, bool]],
    ) -> None:
        if before.placement.same_file:
            committed = await self._commit_live_file(session, before, window, None, None)
        else:
            request = environment.collection_request(resource, window=window)
            async with environment.collect(resource, request) as output:
                reply = read_collected_artifacts(output.stream, request, output.receipt)
                committed = await self._commit_live_file(
                    session,
                    before,
                    window,
                    reply,
                    output.stream if isinstance(reply, ArtifactPage) else None,
                )
        completed.set_result(committed)

    async def _commit_live_file(
        self,
        session: Session,
        before: ArtifactCheckpoint,
        window: ArtifactRange,
        reply: ArtifactPage | ArtifactDeferred | None,
        stream: BinaryIO | None,
    ) -> tuple[int, bool]:
        def commit() -> tuple[int, bool]:
            source = session.source
            page = reply
            if page is None:
                require(before.placement.same_file, "Artifact originals are in another store")
                with workflow_db.read_only(), workflow_db.database(self.root, control=True) as db:
                    db.execute("BEGIN")
                    if not before.placement.matches(
                        self.root, source.address.run_id, Path(source.resource_id)
                    ):
                        raise StaleCheckpoint("Artifact originals changed during collection")
                    page = artifacts.collect(db, source.address.run_id, window)
            with self.registry.observer_writes(session.reservation, session.guard):
                position = self.registry.apply_artifact_page(
                    before, source, window, page, stream, session=nullcontext()
                )
            if before.placement.same_file:
                position = page.end if isinstance(page, ArtifactPage) else window.start
            return position, isinstance(page, ArtifactDeferred)

        work = asyncio.create_task(asyncio.to_thread(commit))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # The file and the reservation must outlive a SQLite operation already dispatched.
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    continue
            work.result()
            raise

    def _observation_failure(self, run: Run, state: _LiveRun, exc: ObservationError) -> None:
        session = state.session
        if session is not None:
            if not isinstance(exc, ObservationRetirementUnknown):
                session.record_failure(exc)
            return
        self._settle_delivery_outcome(run, state, exc.code)

    def _hold_live(self, run: Run, reason: str) -> None:
        try:
            self.update(run, reason=reason, wait_reason="manual")
        except StaleCheckpoint:
            return

    def _hold_retirement(self, run: Run, permit: ObserverReservation) -> None:
        if run.reason is not None or run.wait_reason is not None:
            return

        def hold(latest: Run) -> Run:
            pending = latest.observer_pending
            if (
                _binding_key(latest) == _binding_key(run)
                and pending is not None
                and (permit.source.resource_id, permit.source.start_attempt_id)
                == (latest.resource_id, latest.start_attempt_id)
                and (pending.source, pending.nonce, pending.purpose, pending.local_file)
                == (permit.source, permit.nonce, permit.purpose, permit.local_file)
                and latest.reason is None
                and latest.wait_reason is None
            ):
                return latest.model_copy(
                    update={"reason": UNPROVED_RETIREMENT, "wait_reason": "manual"}
                )
            return latest

        try:
            self.registry.apply(run, hold)
        except StaleCheckpoint:
            return

    def _retire_reader(self, live: _LiveWork, state: _LiveRun, run: Run, now: float) -> None:
        state.verified_until = now
        if state.session is not None and self._close_live_reader(live, run.id, state, run):
            # Only a proved retirement needs an immediate check for the next reader.
            state.reconcile_at = now

    def _close_live_reader(
        self, live: _LiveWork, run_id: str, state: _LiveRun, run: Run | None
    ) -> bool:
        session = state.session
        if session is None:
            return True
        try:
            if not live.sessions.close(run_id):
                return False
        except ObservationRetirementUnknown:
            state.retirement_pending = True
            if (
                run is not None
                and not state.inherited_pending
                and _binding_key(run) == state.binding
            ):
                self._hold_retirement(run, session.reservation)
            return False
        current = self.registry.get(run_id) if run is not None else None
        same_binding = (
            current is not None
            and not state.inherited_pending
            and _binding_key(current) == state.binding
        )
        if same_binding:
            try:
                self._take_file_progress(state, session)
            except OSError, ValueError:
                # The file did not complete; its delivery outcome was retained by the session.
                pass
        else:
            state.file_result = None
        state.session = None
        state.retirement_pending = False
        if same_binding:
            self._settle_delivery_outcome(
                current,
                state,
                session.delivery_outcome(),
                clear_retirement=session.local_retirement_reproved,
                retired=session.reservation,
            )
        elif current is not None and session.local_retirement_reproved:
            self._settle_observer_reason(
                current, binding=_binding_key(current), clear_retirement=True
            )
        return True

    def _settle_delivery_outcome(
        self,
        run: Run | None,
        state: _LiveRun,
        outcome: DeliveryOutcome,
        *,
        clear_retirement: bool = False,
        retired: ObserverReservation | None = None,
    ) -> None:
        diagnosis = None
        if outcome == "eof":
            state.interruptions = 0
        elif outcome != "neutral":
            state.interruptions += 1
            if outcome != "interrupted" or state.interruptions > _RECONCILE_RETRY_LIMIT:
                state.held = True
                diagnosis = str(ObservationError(outcome))
        if run is not None and (clear_retirement or diagnosis is not None):
            recovery = (
                ReaderRecovery(source=retired.source, nonce=retired.nonce)
                if retired is not None
                and run.intake is not None
                and run.detached_approval is None
                and outcome == "interrupted"
                and diagnosis is not None
                else None
            )
            settled = self._settle_observer_reason(
                run,
                binding=state.binding,
                clear_retirement=clear_retirement,
                diagnosis=diagnosis,
                recovery=recovery,
            )
            if (
                recovery is not None
                and settled.reader_recovery is not None
                and settled.reader_recovery.nonce == recovery.nonce
            ):
                state.reader_hold = recovery.nonce

    def _settle_observer_reason(
        self,
        current: Run,
        *,
        binding: tuple[object, ...],
        clear_retirement: bool,
        diagnosis: str | None = None,
        recovery: ReaderRecovery | None = None,
    ) -> Run:
        def settle(latest: Run) -> Run:
            if latest.observer_pending is not None or _binding_key(latest) != binding:
                return latest
            reason, wait = latest.reason, latest.wait_reason
            if clear_retirement and reason == UNPROVED_RETIREMENT and wait == "manual":
                reason, wait = None, None
            if diagnosis is not None and _observing(latest):
                if reason is None and wait is None:
                    reason, wait = diagnosis, "manual"
                    if recovery is not None:
                        latest = latest.model_copy(update={"reader_recovery": recovery})
                elif (
                    recovery is not None
                    and reason != UNPROVED_RETIREMENT
                    and (
                        (
                            latest.operation == "owner"
                            and wait == "owner"
                            and latest.question is not None
                        )
                        or (latest.operation == "reconciliation" and wait == "manual")
                        or wait == "connectivity"
                    )
                ):
                    retained = recovery.model_copy(update={"retained_wait": (wait, reason)})
                    latest = latest.model_copy(update={"reader_recovery": retained})
            return latest.model_copy(update={"reason": reason, "wait_reason": wait})

        try:
            return self.registry.apply(current, settle)
        except StaleCheckpoint:
            return self.registry.get(current.id)

    def _apply_live_view(
        self,
        run_id: str,
        environment: Environment,
        resource: Resource,
        session: Session,
        received_at: float,
        view: ObservationView,
        *,
        schedule_workers: Callable[[Callable[[], None]], bool] | None = None,
    ) -> None:
        def defer(run: Run, effect: Callable[[], None]) -> None:
            assert schedule_workers is not None
            schedule_workers(partial(self._run_live_effect, run, session, received_at, effect))

        with session.applying_view(received_at):
            run = self.registry.get(run_id)
            if not _observing(run):
                return
            if session.source.address.run_id != run_id:
                raise StaleCheckpoint("Observation belongs to another run")
            # The checkpoint and every write below validate the permit in their own
            # transaction. A separate preflight read cannot authorize a later write.
            with self.registry.observer_writes(
                session.reservation,
                partial(session.view_guard, received_at),
                remaining=partial(session.view_remaining, received_at),
            ):
                self.checkpoint(run)
                run = self.apply_view(run, view)
                self.reconcile_view(
                    run, environment, resource, view, defer=defer if schedule_workers else None
                )

    def _run_live_effect(
        self,
        run: Run,
        session: Session,
        received_at: float,
        effect: Callable[[], None],
    ) -> None:
        with self.registry.observer_writes(
            session.reservation,
            partial(session.guard, view_at=received_at),
            remaining=partial(session.view_remaining, received_at),
        ):
            try:
                self.checkpoint(run)
                _bounded_call(_COMMAND_TIMEOUT, effect)
            except StaleCheckpoint:
                return
            except SandboxLost as exc:
                self.checkpoint(run)
                self.handle_lost(run, str(exc))
            except (OSError, ValueError) as exc:
                self.checkpoint(run)
                self.hold_tick_failure(run, exc)

    def _run_limit(self, run: Run) -> int:
        locations = bound_project_locations(self.root)
        if locations is not None:
            installed_payload(locations.installation, run)
        path = config_location(self.root, run.config_path)
        config = load_config(path, config_bytes=run_config_bytes(path, run))
        if locations is not None:
            if run.private_input is not None:
                require(
                    launch_generation(locations.installation) == run.private_generation,
                    "Private Worktree installation changed since submission",
                )
            require(run.intake is not None, "Installed Control requires qualified run intake")
            assert run.intake is not None
            graph = load_run_intake(
                self.root,
                run.config_path,
                run.intake,
                config_bytes=run_config_bytes(path, run),
                detached_runtime=run.detached_approval is not None,
            )
            require(
                read_graph(path, remote=run.target is not None) == run.definition,
                "Control definition changed since submission",
            )
            require_setup_support(run)
            if (approval := run.detached_approval) is not None:
                assert run.image is not None
                load_run_intake(
                    self.root,
                    run.config_path,
                    run.intake.model_copy(update={"policy_sha256": approval.owner_policy_sha256}),
                )
                recheck_provider(self.root, run, config)
                return config["execution"].get("max_parallel_runs", 1)
            from factory.runtime.commands.boundary import require_trusted_local_check_host

            require_trusted_local_check_host(self.root)
            if run.mode == "shared":
                check_shared_checkout(self.root, provision=True)
            check_local_readiness(self.root, graph, config)
            require_installed_runtime_qualification(
                self.root,
                run.mode,
                graph,
                config,
                remote=run.target is not None,
                probe_direct=False,
            )
        elif run.mode == "shared":
            check_shared_checkout(self.root)
            assert run.intake is not None
            locked_graph = run.intake.graph
            selected = {
                locked_graph["agents"][agent_key(node)]["profile"]
                for node in locked_graph["nodes"]
                if not node["depends_on"] and node["agent"] is not None
            }
            require(selected <= config["profiles"].keys(), "Selected run profile is unavailable")
            if any(config["profiles"][name]["runner"] == "acpx" for name in selected):
                executable(config["acpx"]["command"], path.parent)
        return config["execution"].get("max_parallel_runs", 1)

    def has_pending_work(self, runs: list[Run]) -> bool:
        if bound_project_locations(self.root) is None:
            return bool(runs)
        return (
            self._teacher_job is not None
            or any(
                run.reserved or run.wait_reason not in {"configuration", "dependency"}
                for run in runs
            )
            or self._ready_teacher(runs) is not None
        )

    def _ready_teacher(self, runs: list[Run]) -> tuple[str, Run] | None:
        if bound_project_locations(self.root) is None or any(run.reserved for run in runs):
            return None
        jobs = current_database().teacher
        ready = None
        for key in teacher.pending(self.root, jobs=jobs):
            event = teacher.read_event(self.root, key, jobs=jobs)
            if event.kind != "accept" or event.operation != "capture" or event.profile is None:
                continue
            if event.attempts and event.automatic_dispatch != event.attempts[-1].dispatch_id:
                continue
            run = self.registry.lookup(event.incident)
            if (
                run is None
                or run.finished_at is None
                or run.reserved
                or run.mode not in {"shared", "worktree"}
                or run.result is None
                or run.result.outcome != "completed"
                or run.result_id is None
            ):
                continue
            if event.attempts:
                if event.attempts[-1].status != "stopped":
                    return (key, run) if key not in self._teacher_seen else None
            elif ready is None and key not in self._teacher_seen:
                ready = (key, run)
        return ready

    def _capture_teacher(self, key: str, run: Run) -> None:
        jobs = current_database().teacher
        try:
            locations = bound_project_locations(self.root)
            assert locations is not None
            event = teacher.read_event(self.root, key, jobs=jobs)
            require(
                event.generation == launch_generation(locations.installation),
                "Restore the installation generation that produced this Teacher event",
            )
            receipt = ready_result(self.root, run.id, result_id=run.result_id, teacher_event_id=key)
            require(
                receipt is not None
                and receipt.evidence.kind == "journal"
                and receipt.evidence.teacher_seed_id is not None,
                "Teacher requires verified accepted history",
            )
            teacher_dispatch.capture(self.root, key, jobs)
        except (OSError, ValueError) as exc:
            teacher_dispatch.block_capture(self.root, key, jobs, str(exc))

    def _serve(
        self,
        connections: ThreadPoolExecutor,
        executor: ThreadPoolExecutor,
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]],
        operations: dict[str, Future[None]],
        *,
        live: _LiveWork,
        persistent: bool = False,
    ) -> None:
        idle: int = 0
        next_admission = 0.0
        next_idle = 0.0
        next_poll = 0.0
        admission: Future[None] | None = None
        publication: Future[None] | None = None
        while persistent or idle < 4:
            now = time.monotonic()
            if admission is not None and admission.done():
                admission.result()
                admission = None
            if now >= next_admission and admission is None:
                admission = connections.submit(
                    copy_context().run, self._service_admission, connections, executor, probes
                )
                next_admission = now + 0.5
            if publication is not None and publication.done():
                publication.result()
                publication = None
            # A burst of frames must not accelerate publication scans or unrelated retries.
            poll_due = now >= next_poll
            runs, publications = self.registry.poll(
                reserved_only=not poll_due, include_publications=poll_due and publication is None
            )
            if poll_due and now >= next_idle:
                idle = 0 if self.has_pending_work(runs) or publications or publication else idle + 1
                next_idle = now + 0.5
            neighbors = max(0, sum(run.reserved for run in runs) - 1)
            for run_id, current in list(operations.items()):
                if current.done():
                    current.result()
                    del operations[run_id]
            live.poll_due = poll_due
            live_ids = self._service_live(live, runs, neighbors, now)
            for run in runs if poll_due else ():
                if run.id in self._inherited_remote_observers:
                    if run.id not in operations and len(operations) < LIVE_SLOTS:
                        operations[run.id] = executor.submit(
                            copy_context().run, self._reconcile_remote_observer, run
                        )
                    continue
                if run.id in live_ids:
                    continue
                if run.reserved:
                    if run.id not in operations and len(operations) < LIVE_SLOTS:
                        operations[run.id] = executor.submit(
                            copy_context().run, self.tick, run, neighbors
                        )
            if publications:
                publication = executor.submit(copy_context().run, self._publish, publications[0])
            finished_at = time.monotonic()
            if poll_due:
                next_poll = finished_at + _LIVE_TURN
            live.sessions.wait_for_frame(max(0.0, next_poll - finished_at))

    def _publish(self, run: Run) -> None:
        delivery = run.request.delivery
        assert delivery is not None
        try:
            publish_result(self.root, run.id, delivery, automatic=True)
        except (OSError, ValueError) as exc:
            self.registry.record_publication_failure(run.id, str(exc))

    def _service_admission(
        self,
        connections: ThreadPoolExecutor,
        executor: ThreadPoolExecutor,
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]],
    ) -> None:
        if self._teacher_job is not None and self._teacher_job.done():
            self._teacher_job.result()
            self._teacher_job = None
        if self._teacher_job is None and (
            capture := self._ready_teacher(self.registry.list(open_only=True))
        ):
            event_id, run = capture
            self._teacher_seen.add(event_id)
            self._teacher_job = executor.submit(
                copy_context().run, self._capture_teacher, event_id, run
            )
        reachable = self._completed_probes(probes)
        pending = (
            self.registry.admit(
                self._run_limit, reachable, verify_predecessor=self._verify_predecessor
            )
            if self._teacher_job is None
            else {}
        )
        for key, target in pending.items():
            if key not in probes:
                probes[key] = (
                    target,
                    connections.submit(copy_context().run, self.probe, target),
                )

    def probe(self, target: HostTarget) -> tuple[str, Reachability]:
        try:
            material = connection_material(self.root, target)
        except Invalid as exc:
            return "", Reachability(str(exc), manual=True)
        project_id = self.registry.project_id()
        assert project_id is not None
        try:
            sandbox_adapter(target, project_id, material).probe()
            return material.generation, Reachability()
        except OpenSandboxAccessError as exc:
            return material.generation, Reachability(str(exc), manual=True)
        except OSError, ValueError:
            return material.generation, Reachability("Selected sandbox host is not reachable")

    def _completed_probes(
        self,
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]],
    ) -> dict[ConnectionKey, Reachability]:
        results = {}
        for key, (target, future) in list(probes.items()):
            if not future.done():
                continue
            del probes[key]
            generation, result = future.result()
            try:
                current = connection_material(self.root, target).generation
            except Invalid:
                current = ""
            if current == generation:
                results[key] = result
                if result.reason is None:
                    self._verified_connections[key] = generation
                else:
                    self._verified_connections.pop(key, None)
        return results

    def update(self, run: Run, **changes: object) -> Run:
        return self.registry.apply(run, lambda latest: latest.model_copy(update=changes))

    def advance(self, run: Run, outcome: str, **changes: object) -> Run:
        changes.setdefault("wait_reason", "owner" if outcome == "question" else None)
        return self.registry.apply(run, lambda latest: latest.transition(outcome, **changes))

    def tick(self, run: Run, neighbors: int) -> None:
        try:
            if run.operation == "archive":
                self.archive(run)
                return
            if run.operation == "record-outcome":
                run = self.registry.get(run.id)
                if not run.reserved or run.operation != "record-outcome":
                    return
                release_hold = self.release_terminal_input(run)
                if run.terminal_input_id is None or release_hold is not None:
                    require(
                        run.result_id is not None
                        and ready_result(self.root, run.id, result_id=run.result_id, observed=run)
                        is not None,
                        "Run receipt is missing",
                    )
                self.registry.finalize(run.id, observed=run, release_hold=release_hold)
                return
            if run.operation == "cleanup":
                self.cleanup(run)
                return
            run = self.update_question_deadlines(run)
            environment = Environment(self.root, run)
            resource = environment.reconcile()
            if isinstance(resource, Container) and environment.managed and run.prepared_at:
                self.connect_worker_groups(run, environment, resource)
            if isinstance(resource, SandboxResource):
                run = self.reconcile_sandbox_resource(run, environment, resource)
            if run.create_intent and resource is None:
                self.update(run, reason="Run environment creation needs reconciliation")
                return
            if self.reconcile_question_expiry(run, environment, resource):
                return
            if run.stop_reason and run.operation in {
                "preparation",
                "startup",
                "observation",
                "owner",
                "reconciliation",
            }:
                run = self.advance(run, "stop", reason=run.stop_reason)
            if self.hold_worktree_preparation(run):
                return
            match run.operation:
                case "preparation":
                    if run.target is not None:
                        self.prepare_sandbox(run, environment, resource)
                    else:
                        self.prepare(run, environment, resource, neighbors)
                case "startup" | "observation" | "owner" | "reconciliation":
                    self.monitor(run, environment, resource, neighbors)
                case "stop":
                    self.stop(run, environment, resource)
        except StaleCheckpoint:
            return
        except SandboxLost as exc:
            if run.operation in {"archive", "cleanup", "record-outcome"}:
                self.hold_tick_failure(run, exc)
            else:
                self.handle_lost(run, str(exc))
        except (OSError, ValueError) as exc:
            self.hold_tick_failure(run, exc)

    def hold_tick_failure(self, run: Run, exc: OSError | ValueError) -> None:
        latest = self.registry.get(run.id)
        if latest.reserved and not latest.finished_at:
            try:
                if latest.stage == run.stage and latest.stop_reason == run.stop_reason:
                    if isinstance(exc, OpenSandboxCommandError):
                        details = record_error(self.root, latest, exc)
                        latest = self.update(latest, diagnostic=details)
                    kind: WaitReason = (
                        "connectivity" if isinstance(exc, OpenSandboxUnavailable) else "manual"
                    )
                    self.hold(latest, str(exc), kind=kind)
            except StaleCheckpoint:
                return

    def hold_worktree_preparation(self, run: Run) -> bool:
        setup = run.metrics.get("worktree_setup")
        if (
            isinstance(setup, dict)
            and setup.get("state") in {"pending", "failed"}
            and (setup["state"] == "pending" or not run.stop_reason)
        ):
            reason = (
                f"Worktree setup outcome is unknown for {run.id}; reconcile before retrying."
                if setup["state"] == "pending"
                else f"Worktree setup failed with exit {setup['exit_code']}. See runs logs {run.id}."
            )
            if run.wait_reason != "manual":
                self.hold(run, reason)
            return True
        return False

    def update_question_deadlines(self, run: Run) -> Run:
        if run.target is None or not (run.question or run.questions):
            return run
        return self.registry.expire_questions(run.id)

    def reconcile_question_expiry(
        self, run: Run, environment: Environment, resource: Resource | None
    ) -> bool:
        expiry = run.pending_expiry
        if expiry is None or not isinstance(resource, SandboxResource) or run.result is not None:
            return False
        receipt = ExpiryReceipt.model_validate_json(
            environment.call(
                resource,
                "question-expiry",
                expiry.model_dump_json(),
                checkpoint=lambda: self.checkpoint(run),
            )
        )
        require(receipt.command == expiry, "Question expiry receipt has a different identity")
        self.registry.expiry_outcome(run.id, receipt)
        return True

    def connect_worker_groups(
        self, run: Run, environment: Environment, resource: Container
    ) -> None:
        if not resource.running or run.operation == "cleanup" or run.id in self._worker_groups:
            return
        binding = environment.binding("/workspace", resource_id=resource.id)
        require(
            read_binding(environment.directory) == binding and binding.worker_scope is not None,
            "Docker worker exchange differs from the prepared binding",
        )
        assert binding.worker_scope is not None and environment.engine is not None
        self._worker_groups[run.id] = DockerWorkerGroups(
            environment.engine,
            self.registry,
            binding.worker_scope,
            resource,
            environment.directory,
            environment.directory.parent / "worker-groups",
        )

    def confirm_resource(self, run: Run, resource: SandboxResource) -> Run:
        require(
            run.create_intent and resource.run_id == run.id and resource.image == run.image,
            "OpenSandbox resource differs from the create intent",
        )
        return self.update(
            run,
            resource_id=resource.id,
            image_id=resource.image_id,
            platform=resource.platform,
            create_intent=None,
        )

    def reconcile_sandbox_resource(
        self, run: Run, environment: Environment, resource: SandboxResource
    ) -> Run:
        if run.resource_id is None:
            run = self.confirm_resource(run, resource)
        if run.prepared_at:
            self.connect_sandbox_groups(run, environment, resource)
        return run

    def connect_sandbox_groups(
        self, run: Run, environment: Environment, resource: SandboxResource
    ) -> None:
        stand = environment.sandbox_qualification
        if stand is None or run.operation == "cleanup" or run.id in self._worker_groups:
            return
        scope = self._runtime_scope(run, environment, resource)
        exchange = environment.sandbox_exchange()
        stand_login = environment.sandbox_login()
        receipts = environment.directory.parent / "worker-groups"
        receipts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        engine = DockerAdapter(self.root)

        def inspect() -> Container:
            return engine.sandbox_container(
                run.id,
                resource.id,
                scope.address.factory_id,
                stand.image_id,
                exchange,
                stand_login=stand_login,
            )

        self._worker_groups[run.id] = DockerWorkerGroups(
            engine,
            self.registry,
            scope,
            inspect(),
            exchange,
            receipts,
            sandbox_inspect=inspect,
        )

    def prepare_sandbox(
        self, run: Run, environment: Environment, resource: Resource | None
    ) -> None:
        self._verify_managed_git(run, environment)
        if run.preparation_at is None:
            run = self.update(run, preparation_at=time.time())
        if resource is None:
            run, resource = self.create_sandbox(run, environment)
        if resource is None:
            return
        assert isinstance(resource, SandboxResource)
        if resource.expires_at is not None:
            reason = "OpenSandbox requires an expiration for this sandbox"
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )
            return
        if environment.managed:
            if run.start_attempt_id is None:
                run = self.update(run, start_attempt_id=uuid.uuid4().hex)
            environment = Environment(self.root, run)
            self.connect_sandbox_groups(run, environment, resource)

        try:
            environment.prepare(
                resource,
                record=lambda phase: self.record_preparation(run, phase),
                checkpoint=lambda: self.checkpoint(run),
                verify_predecessor=self._verify_predecessor,
            )
        except OpenSandboxPolicyError as exc:
            self.update(run, reason=str(exc), wait_reason="manual")
            return
        except OpenSandboxCommandError as exc:
            latest = self.update(run, diagnostic=record_error(self.root, run, exc))
            reason = str(exc)
            self.advance(
                latest, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )
            return
        self.advance(run, "ready", prepared_at=time.time(), reason=None)

    def checkpoint(self, run: Run) -> None:
        self.registry.apply(run, lambda current: current)

    def checkpoint_answer(self, run: Run) -> None:
        def checked(current: Run) -> Run:
            if current.question != run.question or current.answer != run.answer:
                raise StaleCheckpoint("Owner answer changed before delivery")
            return current

        self.registry.apply(run, checked)

    def create_sandbox(
        self, run: Run, environment: Environment
    ) -> tuple[Run, SandboxResource | None]:
        require(
            not run.create_intent and not run.stop_reason, "Unexpected OpenSandbox create retry"
        )
        assert run.target is not None and environment.sandbox is not None
        current = environment.connection_generation
        verified = self._verified_connections.get(run.target.connection)
        if verified != current:
            if verified is not None:
                self.requeue_sandbox(
                    run,
                    "Sandbox credentials changed after the availability check",
                    count=run.create_count,
                    blocked=False,
                )
                return run, None
            # A restarted host has no in-memory reachability witness for a persisted reserve.
            try:
                environment.sandbox.probe()
            except OpenSandboxAccessError as exc:
                self.requeue_sandbox(run, str(exc), count=run.create_count, blocked=True)
                return run, None
            except OpenSandboxUnavailable as exc:
                self.requeue_sandbox(run, str(exc), count=run.create_count, blocked=False)
                return run, None
        limit = run.create_limit
        require(run.create_count < limit, "OpenSandbox create attempts need owner recovery")
        intent = uuid.uuid4().hex
        run = self.update(
            run,
            create_count=run.create_count + 1,
            create_intent=intent,
            **(
                {"start_attempt_id": intent}
                if environment.sandbox_qualification is not None
                else {}
            ),
        )
        if environment.sandbox_qualification is not None:
            environment = Environment(self.root, run)
        try:
            resource = environment.create(verify_predecessor=self._verify_predecessor)
        except (OpenSandboxCreateUnsent, OpenSandboxAccessError) as exc:
            self.requeue_sandbox(
                run,
                str(exc),
                count=run.create_count - 1,
                blocked=isinstance(exc, OpenSandboxAccessError),
            )
            return run, None
        except OpenSandboxCreateRejected as exc:
            self.requeue_sandbox(
                run,
                str(exc),
                count=run.create_count,
                blocked=run.create_count >= limit,
                retry=exc.temporary,
            )
            return run, None
        assert isinstance(resource, SandboxResource)
        return self.confirm_resource(run, resource), resource

    def requeue_sandbox(
        self,
        run: Run,
        reason: str,
        *,
        count: int,
        blocked: bool,
        retry: bool = True,
    ) -> None:
        def confirmed_absence(current: Run) -> Run:
            if (
                current.stage != run.stage
                or current.create_intent != run.create_intent
                or current.target != run.target
                or current.resource_id is not None
                or not current.reserved
            ):
                raise StaleCheckpoint("Create rejection belongs to an earlier intent")
            if current.stop_reason:
                return current.transition("stop", create_intent=None, create_count=count)
            if not retry:
                return current.transition(
                    "failed",
                    create_intent=None,
                    create_count=count,
                    reason=reason,
                    result=Result(outcome="failed", reason=reason),
                )
            return current.transition(
                "requeue",
                reserved=False,
                admitted_at=None,
                preparation_at=None,
                create_intent=None,
                create_count=count,
                reason=reason,
                admission_blocked=blocked,
            )

        self.registry.change(run.id, confirmed_absence)

    def handle_lost(self, run: Run, reason: str) -> None:
        outcome = {
            "preparation": "failed",
            "startup": "failed",
            "observation": "terminal",
            "owner": "terminal",
            "reconciliation": "terminal",
            "stop": "settled",
        }.get(run.operation)
        updates = {
            "lost_resource": True,
            "result": Result(outcome="failed", reason=reason),
            "reason": reason,
            "question": None,
        }
        try:
            if outcome is not None:
                self.advance(run, outcome, **updates)
        except StaleCheckpoint:
            return

    def prepare(
        self, run: Run, environment: Environment, resource: Resource | None, neighbors: int
    ) -> None:
        self._verify_managed_git(run, environment)
        if run.preparation_at is None:
            run = self.update(run, preparation_at=time.time())
        if run.docker_approval is not None and run.copy_grant is None:
            require(resource is None, "Detached Docker cannot replace an allocated checkout")
            if run.start_attempt_id is None:
                run = self.update(run, start_attempt_id=uuid.uuid4().hex)
            run = self.registry.reserve_copy(run, environment.detached_checkout())
            environment = Environment(self.root, run)
        if resource is None:
            run, resource = self.create_local(run, environment)
            if resource is None:
                return
        if run.resource_id is None:
            if isinstance(resource, Container):
                require(
                    not environment.managed or run.create_intent is not None,
                    "Docker resource has no matching create intent",
                )
                metrics = {
                    **run.metrics,
                    "image_present_before": resource.image_present_before,
                    "image_pull_seconds": resource.image_pull_seconds,
                    "create_seconds": resource.create_seconds,
                    "last_preparation_stage": "container-started"
                    if resource.running
                    else "container-created",
                }
                run = self.update(
                    run,
                    resource_id=resource.id,
                    image_id=resource.image_id,
                    metrics=metrics,
                    create_intent=None,
                )
            else:
                run = self.update(
                    run,
                    resource_id=str(resource),
                    metrics={**run.metrics, "last_preparation_stage": "checkout"},
                )
        if environment.managed:
            if run.start_attempt_id is None:
                run = self.update(run, start_attempt_id=uuid.uuid4().hex)
            environment = Environment(self.root, run)
        if isinstance(resource, Path) and environment.locations is not None:
            run = self.registry.reserve_copy(run, resource)
            environment = Environment(self.root, run)
        if isinstance(resource, Container) and resource.status == "created":
            started = self.start_container(run, environment, resource)
            if started is None:
                return
            resource = started
            run = self.update(
                run,
                metrics={
                    **run.metrics,
                    "start_seconds": resource.start_seconds,
                    "last_preparation_stage": "container-started",
                },
            )
        try:
            run = self.sample(run, environment, resource, neighbors)
            environment.prepare(
                resource,
                record=lambda phase: self.record_preparation(run, phase),
                verify_predecessor=self._verify_predecessor,
            )
        except StaleCheckpoint:
            raise
        except WorktreeSetupHeld as exc:
            self.update(run, reason=str(exc), wait_reason="manual", diagnostic=exc.diagnostic)
            return
        except (OSError, ValueError) as exc:
            latest = self.registry.get(run.id)
            setup = latest.metrics.get("worktree_setup")
            if isinstance(setup, dict) and setup.get("state") == "pending":
                self.hold(latest, f"Worktree setup outcome is unknown: {exc}")
                return
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=str(exc)), reason=str(exc)
            )
            return
        self.advance(
            run,
            "ready",
            prepared_at=time.time(),
            reason=None,
        )

    def create_local(self, run: Run, environment: Environment) -> tuple[Run, Resource | None]:
        managed = environment.engine is not None and environment.managed

        def record_create() -> None:
            nonlocal run
            run = self.update(run, create_intent=uuid.uuid4().hex)

        try:
            self.checkpoint(run)
            resource = environment.create(
                before_docker_create=record_create if managed else None,
                verify_predecessor=self._verify_predecessor,
            )
        except StaleCheckpoint:
            raise
        except DockerCreateRejected as exc:
            return self.confirm_create_rejection(run, str(exc)), None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # An absent managed Docker checkpoint proves no creation was sent.
            if not run.create_intent and (managed or environment.reconcile() is None):
                self.advance(
                    run, "failed", result=Result(outcome="failed", reason=str(exc)), reason=str(exc)
                )
            return run, None
        return run, resource

    def confirm_create_rejection(self, run: Run, reason: str) -> Run:
        def rejected(current: Run) -> Run:
            if (
                not current.reserved
                or run.create_intent is None
                or current.create_intent != run.create_intent
                or current.stage != run.stage
                or current.resource_id is not None
            ):
                raise StaleCheckpoint("Docker rejection belongs to another create attempt")
            if current.stop_reason:
                return current.transition("stop", create_intent=None, reason=current.stop_reason)
            return current.transition(
                "failed",
                create_intent=None,
                result=Result(outcome="failed", reason=reason),
                reason=reason,
            )

        return self.registry.change(run.id, rejected)

    def start_container(
        self, run: Run, environment: Environment, resource: Container
    ) -> Container | None:
        engine = environment.engine
        assert engine is not None
        self.checkpoint(run)
        try:
            return engine.start(resource)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            observed = engine.inspect(run.id, resource.id)
            require(
                observed is not None and observed.image_id == resource.image_id,
                "Docker start outcome needs reconciliation",
            )
            assert observed is not None
            if observed.status == "created":
                self.update(run, reason=str(exc))
                return None
            return observed

    def record_preparation(self, run: Run, phase: dict[str, object]) -> None:
        self.registry.apply(
            run,
            lambda latest: latest.model_copy(
                update={
                    "metrics": {
                        **latest.metrics,
                        **phase,
                        "last_preparation_stage": phase["last_preparation_stage"],
                    }
                },
            ),
        )

    def apply_pilot_answers(
        self, run: Run, directory: Path, *, fence_delivery: bool = False
    ) -> None:
        binding = read_binding(directory)
        require(
            binding.run_id == run.id
            and binding.pilot_bundle_sha256 == run.pilot_bundle_sha256
            and binding.intake == run.intake,
            "Pilot receiver binding changed",
        )
        commands = self.registry.pending_answers(run.id)
        if not commands:
            return
        ledger = Ledger(Path(binding.workspace))
        for command in commands:
            rejection: str | None = None
            with lock(directory / "receiver.lock", wait=True), ledger.locked(wait=True):
                pilot_state = ledger.read()
                require(
                    pilot_state["run_id"] == run.id
                    and runtime_fingerprint(pilot_state) == binding.runtime_sha256,
                    "Pilot journal belongs to another run",
                )
                if fence_delivery:
                    self.registry.begin_answer_delivery(run, command)
                try:
                    require(
                        not (directory / "stop.json").exists(),
                        "Run was stopped before answer application",
                    )
                    record_pilot_answer_locked(ledger, pilot_state, command)
                except Invalid as exc:
                    rejection = str(exc)
            self.registry.answer_outcome(
                run.id, command, "rejected" if rejection is not None else "unknown", rejection
            )

    def _reconcile_pilot_answers(self, run: Run, observation: ObservationView) -> None:
        if observation.run_id != run.id:
            return
        for command in self.registry.pending_answers(run.id, include_unknown=True):
            observed = next(
                (
                    question
                    for question in observation.questions
                    if question.id == command.question_id
                ),
                None,
            )
            if observed is None or (observed.command_id, observed.dispatch_id, observed.epoch) != (
                command.command_id,
                command.dispatch_id,
                command.epoch,
            ):
                closed = (
                    observed is not None
                    and observed.delivery == "closed"
                    and observed.command_id is None
                    and (observed.dispatch_id, observed.epoch)
                    == (command.dispatch_id, command.epoch)
                )
                if command.state == "recorded" and (
                    closed or observation.stop_applied or observation.result
                ):
                    self.registry.answer_outcome(
                        run.id,
                        command,
                        "rejected",
                        "Original question closed before recording the answer"
                        if closed
                        else "Runtime finished before recording the answer",
                        only_if_recorded=True,
                    )
                continue
            if observed.delivery in {
                "saved",
                "unknown",
                "accepted",
            }:
                self.registry.answer_outcome(run.id, command, "unknown")
            if observed.delivery == "accepted":
                self.registry.answer_outcome(run.id, command, "accepted")
            elif observed.delivery == "saved" and (observation.stop_applied or observation.result):
                self.registry.answer_outcome(
                    run.id, command, "rejected", "Runtime closed before sending the saved answer"
                )
            elif observed.delivery == "closed":
                self.registry.answer_outcome(
                    run.id, command, "rejected", "Original question closed before acknowledgement"
                )

    def monitor(
        self, run: Run, environment: Environment, resource: Resource | None, neighbors: int
    ) -> None:
        require(resource is not None, "Run environment is unavailable")
        assert resource is not None
        observation = self.update_receiver(run, environment, resource)
        if isinstance(resource, Container) and environment.managed and not run.start_confirmed:
            self.start_receiver(run, environment, resource, observation)
            return
        run = self.apply_view(run, observation)
        run = self.sample(run, environment, resource, neighbors)
        self.reconcile_view(run, environment, resource, observation)

    def reconcile_view(
        self,
        run: Run,
        environment: Environment,
        resource: Resource,
        observation: ObservationView,
        *,
        defer: Callable[[Run, Callable[[], None]], None] | None = None,
    ) -> None:
        self._reconcile_pilot_answers(run, observation)
        unresolved = observation.unresolved_nodes
        if observation.worker_scope is None and not environment.managed:
            self.registry.release_workers(
                run.id, [*observation.settled_workers, *observation.obsolete_workers]
            )
        elif (
            observation.worker_scope is not None
            and observation.process == "alive"
            and observation.journal_status is not None
        ):
            settled = set(observation.settled_workers)
            unresolved = [
                node
                for node, attempt in observation.journal_status.nodes.items()
                if attempt.status == "unknown" and attempt.dispatch_id not in settled
            ]
        run = self.restore_pool_wait(run, observation, unresolved)
        allow_workers = (
            observation.process == "alive"
            and not run.stop_reason
            and observation.result is None
            and not unresolved
            and run.operation != "reconciliation"
            and (
                not environment.managed
                or bool(observation.worker_requests)
                or bool(observation.held_worker_requests)
                or bool(observation.worker_confirmations_pending)
            )
        )
        if allow_workers and defer is None:
            # Deferred effects take this checkpoint in _run_live_effect when they start.
            self.checkpoint(run)
            self._observe_workers(run, environment, resource, observation)
        if run.operation == "startup":
            if isinstance(resource, SandboxResource):
                self.start_receiver(run, environment, resource, observation)
            else:
                self.start(run, environment, resource, observation)
        elif observation.result is not None:
            self.advance(run, "terminal", result=observation.result, question=None, reason=None)
        elif observation.process != "alive":
            if (
                defer is not None
                and observation.abrupt_exit
                and bound_project_locations(self.root) is not None
            ):
                defer(run, partial(self.recover_local_exit, run))
            else:
                self.hold_exited(run, observation)
        elif observation.question is not None:
            if run.operation == "reconciliation":
                run = self.recovery_progress(run)
                if run.operation == "reconciliation":
                    return
            if run.operation == "observation":
                self.advance(
                    run,
                    "question",
                    question=observation.question,
                    question_at=observation.question.opened_at,
                    reason=None,
                )
            elif observation.question != run.question:
                self.update(
                    run,
                    question=observation.question,
                    question_at=observation.question.opened_at,
                    reason=None,
                )
        elif unresolved:
            nodes = ", ".join(unresolved)
            self.hold(run, f"Implement journal needs recovery at: {nodes}")
        elif run.operation in {"owner", "reconciliation"}:
            if run.operation == "owner":
                self.advance(run, "answered", question=None, question_at=None, reason=None)
            else:
                self.recovery_progress(run)
        if allow_workers and defer is not None:
            current = self.registry.get(run.id)
            if _observing(current) and _binding_key(current) == _binding_key(run):
                defer(
                    current,
                    partial(self._observe_workers, current, environment, resource, observation),
                )

    def _observe_workers(
        self, run: Run, environment: Environment, resource: Resource, observation: ObservationView
    ) -> None:
        if isinstance(resource, SandboxResource) and not environment.managed:
            self.admit_sandbox_workers(run, environment, resource, observation)
        elif observation.worker_scope is not None and (
            not isinstance(resource, SandboxResource) or run.start_confirmed
        ):
            self.confirm_managed_workers(run, environment, resource, observation)
            self.admit_managed_workers(run, environment, resource, observation)
        elif not environment.managed:
            self.admit_workers(run, environment, obsolete=set(observation.obsolete_workers))

    def restore_pool_wait(
        self, run: Run, observation: ObservationView, unresolved: list[str]
    ) -> Run:
        if (
            run.operation != "reconciliation"
            or run.stop_reason
            or observation.result is not None
            or observation.worker_scope is None
            or observation.process != "alive"
            or unresolved
        ):
            return run
        waiting = {lease.dispatch for lease in observation.worker_requests}.difference(
            observation.obsolete_workers, observation.settled_workers
        )
        if not waiting and not observation.worker_confirmations_pending:
            return run
        # The scoped receiver proves a live capacity wait even if its journal did not advance.
        return self.advance(run, "active", reason=None, recovery_hold=None)

    def update_receiver(
        self, run: Run, environment: Environment, resource: Resource
    ) -> Observation:
        if environment.managed and isinstance(resource, Path) and environment.locations is None:
            self.apply_pilot_answers(run, environment.directory)
        elif environment.managed and (run.start_confirmed or environment.locations is not None):
            self.apply_managed_answers(run, environment, resource)
        if run.answer is not None:
            self.checkpoint(run)
            self.deliver_answer(run, environment, resource)
        return environment.observe(resource)

    def _runtime_scope(self, run: Run, environment: Environment, resource: Resource) -> WorkerScope:
        binding = (
            environment.binding(WORKSPACE, resource_id=resource.id)
            if isinstance(resource, SandboxResource)
            else read_binding(environment.directory)
        )
        scope = binding.worker_scope
        require(
            scope is not None
            and scope.address.run_id == run.id
            and scope.address.factory_id == self.registry.project_id()
            and scope.resource_id == run.resource_id
            and scope.start_attempt_id == run.start_attempt_id,
            "Operation belongs to another Runtime binding",
        )
        assert scope is not None
        return scope

    def apply_managed_answers(
        self,
        run: Run,
        environment: Environment,
        resource: Resource,
        *,
        fence_delivery: bool = False,
    ) -> None:
        commands = self.registry.pending_answers(run.id)
        if not commands:
            return
        scope = self._runtime_scope(run, environment, resource)
        for command in commands:
            self.checkpoint(run)
            payload = environment.directory / f"answer-command-{command.command_id}.json"
            if isinstance(resource, SandboxResource):
                assert environment.sandbox is not None
                environment.sandbox.write_file(
                    resource,
                    f"{SCRATCH}/{payload.name}",
                    command.model_dump_json().encode(),
                    checkpoint=lambda: self.checkpoint(run),
                )
            else:
                atomic_json(payload, command.model_dump(mode="json"))
            try:
                # An installed Local receiver can claim the command in Control after
                # it obtains both write locks. A detached receiver cannot reach Control.
                if fence_delivery and not isinstance(resource, Path):
                    self.registry.begin_answer_delivery(run, command)
                reply = AnswerDelivery.model_validate_json(
                    environment.call(
                        resource,
                        "managed-answer",
                        scope.model_dump_json(),
                        command.command_id,
                        checkpoint=lambda: self.checkpoint(run),
                    )
                )
            finally:
                if not isinstance(resource, SandboxResource):
                    payload.unlink(missing_ok=True)
            self.checkpoint(run)
            require(
                reply.command_id == command.command_id, "Answer receipt belongs to another command"
            )
            self.registry.answer_outcome(run.id, command, reply.state, reply.reason, observed=run)

    def hold_exited(self, run: Run, observation: ObservationView) -> None:
        if observation.abrupt_exit and bound_project_locations(self.root) is not None:
            self.recover_local_exit(run)
            return
        if (
            run.operation == "owner"
            and run.answer is not None
            and observation.question is None
            and observation.journal_status is not None
            and observation.journal_status.answers.get(run.answer.question) == run.answer.text
        ):
            run = self.advance(run, "answered", question=None, question_at=None, reason=None)
        self.hold(run, "Implement coordinator process exited")

    def recover_local_exit(self, run: Run) -> None:
        try:
            recover_run(self.root, self.registry, run, automatic=True)
        except (OSError, ValueError) as exc:
            reason = f"Runtime recovery for {run.id}: {exc}"
            if run.wait_reason != "manual" or run.reason != reason:
                self.hold(run, reason)

    @staticmethod
    def recovery_receipt(run: Run) -> str | None:
        status = run.journal_status
        if status is None:
            return None
        state = digest(status.model_dump_json().encode())
        return f"{run.stage}:{run.operation}:{state}"

    def recovery_progress(self, run: Run) -> Run:
        receipt = self.recovery_receipt(run.transition("active"))
        if receipt is None:
            return run
        if receipt in run.recovery_seen:
            reason = "Confirmed recovery returned to the same journal checkpoint"
            if (
                run.recovery_hold == receipt
                and run.reason == reason
                and run.wait_reason == "manual"
            ):
                return run
            return self.update(
                run,
                reason=reason,
                recovery_hold=receipt,
                wait_reason="manual",
            )
        return self.advance(
            run,
            "active",
            reason=None,
            recovery_hold=None,
            recovery_seen=(receipt,),
        )

    def start_receiver(
        self,
        run: Run,
        environment: Environment,
        resource: SandboxResource | Container,
        observation: ObservationView,
    ) -> None:
        if not run.start_requested:
            run = self.update(
                run, start_requested=True, start_attempt_id=run.start_attempt_id or uuid.uuid4().hex
            )
        assert run.start_attempt_id is not None
        expected = StartReceipt(
            run_id=run.id, resource_id=resource.id, start_attempt_id=run.start_attempt_id
        )
        if observation.start_receipt is not None:
            self.confirm_start(run, observation.start_receipt, expected)
        elif observation.process == "unstarted":
            self._verify_managed_git(run, environment)
            if isinstance(resource, SandboxResource):
                assert environment.sandbox is not None
                environment.sandbox.verify_egress(resource)
            self.checkpoint(run)
            response = environment.call(
                resource,
                "remote-start",
                resource.id,
                run.start_attempt_id,
                checkpoint=lambda: self.checkpoint(run),
            )
            if response.strip() != "null":
                self.confirm_start(run, StartReceipt.model_validate_json(response), expected)
        elif observation.process == "exited":
            self.hold(run, "Receiver start intent needs reconciliation")

    def confirm_start(self, run: Run, actual: StartReceipt, expected: StartReceipt) -> None:
        require(
            (actual.run_id, actual.resource_id) == (expected.run_id, expected.resource_id),
            "Receiver start receipt has a different resource binding",
        )
        if actual != expected:
            self.update(run, reason="Receiver returned a receipt for an earlier startup attempt")
            return
        self.advance(run, "started", start_confirmed=True, started_at=time.time(), reason=None)

    def admit_sandbox_workers(
        self,
        run: Run,
        environment: Environment,
        resource: SandboxResource,
        observation: ObservationView,
    ) -> None:
        require(observation.worker_scope is None, "Scoped Runtime requires typed worker admission")
        if not run.start_confirmed or run.start_attempt_id is None or run.stop_reason:
            return
        expected = StartReceipt(
            run_id=run.id,
            resource_id=resource.id,
            start_attempt_id=run.start_attempt_id,
        )
        require(
            observation.start_receipt == expected, "Worker report lacks the current start receipt"
        )
        settled = {*observation.obsolete_workers, *observation.settled_workers}
        pending = [
            request for request in observation.worker_requests if request.dispatch not in settled
        ]
        if not pending:
            return
        assert environment.sandbox is not None
        environment.sandbox.verify_egress(resource)
        path = config_location(self.root, run.config_path)
        limits = load_worker_limits(path, config_bytes=run_config_bytes(path, run))
        for lease in pending:
            require(lease.run_id == run.id, "OpenSandbox worker lease identity mismatch")
            if lease.pool not in limits:
                continue
            granted = self.registry.worker_lease(lease, limits[lease.pool])
            if granted:
                self.checkpoint(run)
                environment.call(
                    resource,
                    "remote-grant",
                    resource.id,
                    run.start_attempt_id,
                    lease.dispatch,
                    lease.fingerprint(),
                    checkpoint=lambda: self.checkpoint(run),
                )

    def start(
        self, run: Run, environment: Environment, resource: Resource, observation: ObservationView
    ) -> None:
        if observation.journal is not None:
            self.advance(run, "started", started_at=time.time(), reason=None)
        elif observation.process == "unstarted":
            self._verify_managed_git(run, environment)
            self.update(run, start_requested=True)
            environment.call(resource, "start", detach=True)
        elif observation.process == "exited":
            reason = "Implement coordinator exited before journal creation"
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )

    def _verify_managed_git(self, run: Run, environment: Environment) -> None:
        if not environment.managed or run.intake is None:
            return
        require(run.base is not None, "Managed run lacks its approved Git base")
        assert run.base is not None
        verify_owner_git_base(
            self.root,
            run.base.commit,
            tree_sha=run.private_input.tree if run.private_input is not None else None,
        )

    def admit_managed_workers(
        self, run: Run, environment: Environment, resource: Resource, observation: ObservationView
    ) -> None:
        scope = observation.worker_scope
        assert scope is not None
        if observation.held_worker_requests:
            self.registry.pause_worker_requests(run.id, observation.held_worker_requests)
        if not observation.worker_requests:
            return
        path = config_location(self.root, run.config_path)
        limits = load_worker_limits(path, config_bytes=run_config_bytes(path, run))
        if isinstance(resource, SandboxResource):
            assert environment.sandbox is not None
            environment.sandbox.verify_egress(resource)
        settled = {*observation.obsolete_workers, *observation.settled_workers}

        for lease in observation.worker_requests:
            if lease.dispatch not in settled and lease.pool in limits:
                ticket = worker_ticket(scope, lease)
                if (
                    isinstance(resource, SandboxResource)
                    and environment.sandbox_qualification is not None
                ):
                    self._worker_groups[run.id].record_sandbox_lease(ticket, lease)
                slot = self.registry.request_worker_slot(ticket, limits[lease.pool])
                if slot:
                    checked = partial(self._check_worker_effect, run, ticket)
                    checked()
                    try:
                        reply = environment.call(
                            resource, "worktree-grant", ticket.model_dump_json(), checkpoint=checked
                        )
                    finally:
                        checked()
                    receipt = WorkerTicket.model_validate_json(reply)
                    require(receipt == ticket, "Receiver acknowledged another worker ticket")

    def confirm_managed_workers(
        self, run: Run, environment: Environment, resource: Resource, observation: ObservationView
    ) -> None:
        pending = set(observation.worker_confirmations_pending)
        for evidence in observation.worker_evidence:
            if evidence.ticket.dispatch_id in pending:
                binding = evidence.binding
                require(binding is not None, "Worker confirmation has no session binding")
                assert binding is not None
                confirmation = WorkerConfirmation(ticket=evidence.ticket, binding=binding)
                checked = partial(
                    self._check_worker_effect, run, confirmation.ticket, binding=binding
                )
                checked()
                try:
                    reply = environment.call(
                        resource,
                        "worktree-confirm",
                        confirmation.model_dump_json(),
                        checkpoint=checked,
                    )
                finally:
                    checked()
                receipt = WorkerConfirmation.model_validate_json(reply)
                require(receipt == confirmation, "Receiver acknowledged another worker binding")

    def _check_worker_effect(
        self, run: Run, ticket: WorkerTicket, *, binding: WorkerBinding | None = None
    ) -> None:
        self.checkpoint(run)
        try:
            self.registry.check_worker_grant(ticket, binding=binding)
        except Invalid as exc:
            raise StaleCheckpoint("Worker authority changed during Runtime command") from exc

    def _reconcile_worker_evidence(self, run: Run, observation: ObservationView) -> None:
        if (
            (run.target is None or run.start_confirmed)
            and (run.pilot_bundle_sha256 is not None or run.intake is not None)
            and run.start_attempt_id is not None
            and run.prepared_at
        ):
            scope = observation.worker_scope
            require(
                scope is not None
                and scope.address.run_id == run.id
                and scope.resource_id == run.resource_id
                and scope.start_attempt_id == run.start_attempt_id,
                "Observation belongs to another Runtime binding",
            )
            assert scope is not None
            if run.mode == "container" and (
                run.start_confirmed or observation.start_receipt is not None
            ):
                require(
                    observation.start_receipt
                    == StartReceipt(
                        run_id=run.id,
                        resource_id=scope.resource_id,
                        start_attempt_id=scope.start_attempt_id,
                    ),
                    "Observation belongs to another Runtime attempt",
                )
            current, confirmed = self.registry.checkpoint_workers(
                run, scope.address.factory_id, observation.worker_evidence
            )
            for evidence in observation.worker_evidence:
                require(
                    evidence.ticket.scope.address == scope.address
                    and evidence.ticket.scope.start_attempt_id == scope.start_attempt_id,
                    "Worker evidence belongs to another Runtime",
                )
                if (
                    evidence.status == "not_created"
                    and evidence.ticket.dispatch_id not in current.worker_admissions
                ):
                    continue
                if evidence not in confirmed:
                    observe_worker(self.registry, evidence)

    def apply_view(self, run: Run, observation: ObservationView) -> Run:
        self._reconcile_worker_evidence(run, observation)
        updates = []
        if observation.stop_applied and not run.stop_applied:
            require(run.stop_reason is not None, "Runtime reported an unrequested stop")
            updates.append(
                RunUpdate(
                    source_id="runtime:stop-applied",
                    kind="stop_applied",
                    data={"reason": run.stop_reason},
                )
            )
        outcomes: dict[str, object] = {
            "journal": observation.journal or run.journal,
            "first_worker_at": run.first_worker_at or observation.first_worker_at,
            "journal_status": observation.journal_status or run.journal_status,
            "questions": tuple(observation.questions),
            "stop_applied": run.stop_applied or observation.stop_applied,
        }
        if observation.journal is not None:
            routes = tuple(
                route.model_dump(mode="json", exclude={"provider_pause_ended"})
                for route in observation.role_routes
            )
            outcomes["routes"] = routes
            provider_waits = dict(run.provider_waits)
            now = time.time()
            receipt = observation.start_receipt
            trusted_attempt = run.target is None or (
                run.start_confirmed
                and receipt is not None
                and (receipt.run_id, receipt.resource_id, receipt.start_attempt_id)
                == (run.id, run.resource_id, run.start_attempt_id)
            )
            for route in observation.role_routes if trusted_attempt else ():
                spans = provider_waits.get(route.dispatch_id, ())
                waiting = bool(spans and spans[-1].ended_at is None)
                if route.provider_pause is not None and not waiting:
                    provider_waits[route.dispatch_id] = (
                        *spans,
                        WaitSpan(reason="provider", began_at=now),
                    )
                elif route.provider_pause_ended and waiting:
                    provider_waits[route.dispatch_id] = (
                        *spans[:-1],
                        spans[-1].model_copy(update={"ended_at": now}),
                    )
            outcomes["provider_waits"] = provider_waits
            if (
                run.wait_reason == "connectivity"
                and observation.process == "alive"
                and not run.recovery_hold
            ):
                outcomes.update(wait_reason=None, reason=None)
            elif run.wait_reason == "provider":
                outcomes["wait_reason"] = None
        return self.registry.apply(
            run,
            lambda latest: latest.model_copy(update=outcomes),
            facts=updates,
        )

    def hold(self, run: Run, reason: str, *, kind: WaitReason = "manual") -> None:
        if run.target is not None:
            self.registry.pause_worker_requests(run.id)
        if kind == "connectivity" or run.operation not in {"observation", "owner"}:
            self.update(run, reason=reason, wait_reason=kind)
            return
        receipt = self.recovery_receipt(run)
        self.advance(
            run,
            "reconcile",
            reason=reason,
            wait_reason=kind,
            recovery_seen=(receipt,) if receipt is not None else (),
        )

    def sample(self, run: Run, environment: Environment, resource: Resource, neighbors: int) -> Run:
        if not isinstance(resource, Container):
            return run
        assert environment.engine is not None
        try:
            sample = environment.engine.sample(resource)
        except OSError, ValueError:
            return self.update(
                run,
                metrics={
                    **run.metrics,
                    "missed_observations": int(str(run.metrics.get("missed_observations", 0))) + 1,
                    "last_missed_observation_at": time.time(),
                },
            )
        stats = run.metrics
        memory = sample["memory_mib"]
        prior = stats.get("peak_memory_mib")
        baseline = stats.get("initial_rx_bytes", sample["network_rx_bytes"])
        rx = sample["network_rx_bytes"]
        network = stats.get("preparation_rx_bytes")
        if run.first_worker_at is None and isinstance(baseline, int) and isinstance(rx, int):
            network = max(0, rx - baseline)
        return self.update(
            run,
            metrics={
                **stats,
                **sample,
                "peak_memory_mib": max(prior, memory)
                if isinstance(prior, (float, int)) and memory is not None
                else memory
                if memory is not None
                else prior,
                "initial_rx_bytes": baseline,
                "preparation_rx_bytes": network,
                "maximum_other_slots": max(
                    int(str(stats.get("maximum_other_slots", 0))), neighbors
                ),
            },
        )

    def admit_workers(
        self, run: Run, environment: Environment, *, obsolete: Collection[str] = ()
    ) -> None:
        requests = sorted((environment.directory / "leases").glob("*.request"))
        pending = [
            request
            for request in requests
            if request.stem not in obsolete and not request.with_suffix(".granted").is_file()
        ]
        if not pending:
            return
        limits = load_worker_limits(config_location(self.root, run.config_path))
        for path in pending:
            require(not path.is_symlink(), "Unsafe worker lease request")
            lease = Lease.model_validate_json(path.read_bytes())
            require(
                lease.run_id == run.id and lease.dispatch == path.stem,
                "Worker lease identity mismatch",
            )
            if lease.pool not in limits:
                continue
            granted = self.registry.worker_lease(lease, limits[lease.pool])
            if granted:
                self.checkpoint(run)
                atomic_json(path.with_suffix(".granted"), lease.model_dump(mode="json"))

    def stop(
        self,
        run: Run,
        environment: Environment,
        resource: Resource | None,
        *,
        verify_first: bool = False,
    ) -> None:
        reason = run.stop_reason
        assert reason is not None
        managed = environment.managed
        if resource is not None and run.prepared_at is not None:
            scope = None
            if managed and run.start_attempt_id is not None:
                scope = self._runtime_scope(run, environment, resource)
            self.checkpoint(run)
            if verify_first:
                # This command-specific read verifies the original intent after an
                # ambiguous reply. It does not ingest facts or drive live observation.
                verified = environment.observe(resource)
                self._check_stop_view(run, verified, scope)
                if verified.result is not None:
                    self._record_stop_view(run, verified, scope)
                    return
                if (
                    verified.process == "unknown"
                    or verified.stop_applied
                    and verified.active_commands
                ):
                    return
                if verified.stop_applied and verified.journal is None:
                    if verified.process == "alive":
                        return
                    run, _ = self._record_stop_view(run, verified, scope)
                    self.advance(run, "settled", result=Result(outcome="cancelled", reason=reason))
                    return
            extra = (scope.model_dump_json(),) if scope is not None else ()
            observed = ObservationView.model_validate_json(
                environment.call(
                    resource, "stop", reason, *extra, checkpoint=lambda: self.checkpoint(run)
                )
            )
            if verify_first:
                self._check_stop_view(run, observed, scope)
            run, settled = self._record_stop_view(run, observed, scope)
            if settled:
                return
            if observed.journal is not None or observed.process in {"alive", "unknown"}:
                return
        if managed and run.journal is not None:
            return
        self.advance(run, "settled", result=Result(outcome="cancelled", reason=reason))

    @staticmethod
    def _check_stop_view(run: Run, view: ObservationView, scope: WorkerScope | None) -> None:
        require(view.run_id == run.id, "Stop view belongs to another run")
        require(scope is None or view.worker_scope == scope, "Stop view has another Runtime scope")
        require(
            run.journal is None or view.journal in (None, run.journal),
            "Stop view belongs to another Runtime journal",
        )
        remote_cut = (
            run.mode == "container"
            and scope is not None
            and (
                view.journal is not None
                or view.result is not None
                or view.start_receipt is not None
            )
        )
        if run.start_confirmed or remote_cut:
            expected = (run.id, run.resource_id, run.start_attempt_id)
            receipt = view.start_receipt
            require(
                receipt is not None
                and (receipt.run_id, receipt.resource_id, receipt.start_attempt_id) == expected,
                "Stop view belongs to another Runtime attempt",
            )

    def _record_stop_view(
        self, run: Run, view: ObservationView, scope: WorkerScope | None
    ) -> tuple[Run, bool]:
        if (
            scope is not None
            or view.result is not None
            or view.journal is not None
            or view.start_receipt is not None
        ):
            self._check_stop_view(run, view, scope)
        self.checkpoint(run)
        if run.mode == "container" and scope is not None and view.start_receipt is not None:
            if not run.start_confirmed:
                run = self.update(run, start_confirmed=True, started_at=time.time())
        self._reconcile_worker_evidence(run, view)
        if view.stop_applied and not run.stop_applied:
            assert run.stop_reason is not None
            run = self.registry.apply(
                run,
                lambda latest: latest.model_copy(update={"stop_applied": True}),
                facts=[
                    RunUpdate(
                        source_id="runtime:stop-applied",
                        kind="stop_applied",
                        data={"reason": run.stop_reason},
                    )
                ],
            )
        self._reconcile_pilot_answers(run, view)
        if view.result is not None:
            return self.advance(
                run,
                "settled",
                result=view.result,
                question=None,
                journal=view.journal or run.journal,
            ), True
        return run, False

    def archive(self, run: Run) -> None:
        run = self.registry.get(run.id)
        if ready_result(self.root, run.id) is not None:
            return
        require(run.operation == "archive", "Run is not at the archive stage")
        if run.observer_pending is not None:
            if not self._reconcile_terminal_command(run, run.observer_pending):
                self._hold_retirement(run, run.observer_pending)
                return
            run = self.registry.get(run.id)
        if run.lost_resource:
            accept_result(self.root, run, None, None, None)
            return
        if has_complete_closure(self.root, run):
            with open_verified_closure(self.root, run) as prepared:
                environment = None
                resource = None
                if run.mode == "container" and not has_retained_git(self.root, run):
                    environment = Environment(self.root, run)
                    resource = environment.reconcile()
                elif run.mode != "container" and run.resource_id is not None:
                    checkout = Path(run.resource_id)
                    resource = checkout if checkout.is_dir() else None
                accept_result(self.root, run, prepared, environment, resource)
            return
        environment = Environment(self.root, run)
        resource = environment.reconcile()
        if run.journal is None:
            view = None
            if run.start_requested:
                require(resource is not None, "Runtime start and cessation are unproved")
                assert resource is not None
                view = _bounded_call(_COMMAND_TIMEOUT, partial(environment.observe, resource))
            accept_result(self.root, run, None, environment, resource, prestart=view)
            return
        require(
            resource is not None, "Original environment or complete terminal capture is missing"
        )
        assert resource is not None
        view = _bounded_call(
            _COMMAND_TIMEOUT, partial(environment.observe, resource, terminal=True)
        )
        if view.process in {"alive", "unknown"}:
            return
        self._reconcile_worker_evidence(run, view)
        asyncio.run(prepare_closure(self.root, run, environment, resource, view=view))
        with open_verified_closure(self.root, run) as prepared:
            accept_result(self.root, self.registry.get(run.id), prepared, environment, resource)

    def _reconcile_terminal_command(self, run: Run, permit: ObserverReservation) -> bool:
        if (
            not self._owns_host_lock
            or self._open_observation is not None
            or run.target is None
            or permit.purpose != "terminal_collect"
            or permit.phase not in {"observe", "produce"}
            or permit.execution_id is None
            or self._inherited_terminal_permits.pop(run.id, None) != permit
        ):
            return False
        return self._retire_remote_command(run, permit)

    def _reconcile_remote_observer(self, run: Run) -> None:
        inherited = self._inherited_remote_observers.pop(run.id, None)
        if (
            not self._owns_host_lock
            or self._open_observation is not None
            or inherited is None
            or _binding_key(inherited) != _binding_key(run)
            or (inherited.image, inherited.image_id, inherited.platform)
            != (run.image, run.image_id, run.platform)
            or (permit := inherited.observer_pending) is None
            or run.observer_pending != permit
        ):
            return
        try:
            retired = self._retire_remote_command(run, permit)
        except OSError, ValueError, subprocess.TimeoutExpired:
            retired = False
        if not retired:
            self._hold_retirement(run, permit)

    def _retire_remote_command(self, run: Run, permit: ObserverReservation) -> bool:
        environment = Environment(self.root, run)
        if run.target is None:
            if not asyncio.run(environment.confirm_docker_observer_exit(permit)):
                return False
            self.registry.clear_inherited_docker_observer(run, permit)
        else:
            if not asyncio.run(environment.confirm_sandbox_command_exit(permit)):
                return False
            self.registry.clear_inherited_sandbox_command(run, permit)
        self._settle_observer_reason(
            self.registry.get(run.id), binding=_binding_key(run), clear_retirement=True
        )
        return True

    def release_terminal_input(self, run: Run) -> str | None:
        if run.terminal_input_id is None:
            return None
        if not self._owns_host_lock:
            return _HELD_TERMINAL_INPUT
        from factory.isolated_runs.history import terminal_payloads_for_release

        try:
            dependents = self.registry.terminal_input_release_inputs(run)
            payloads = terminal_payloads_for_release(self.root, run)
            for payload in payloads:
                require(
                    self.registry.terminal_input_release_inputs(run) == dependents,
                    "Terminal transfer dependents changed before disposal",
                )
                self._unlink_terminal_payload(payload)
        except Invalid as exc:
            return f"Terminal transfer retained. {exc}"
        except OSError, ValueError:
            return _HELD_TERMINAL_INPUT
        return None

    @staticmethod
    def _unlink_terminal_payload(payload: TerminalPayload) -> None:
        path = payload.path
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(parent)
            require(
                (directory.st_dev, directory.st_ino) == payload.parent_identity,
                "Terminal payload parent changed before disposal",
            )
            item = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(
                stat.S_ISREG(item.st_mode)
                and item.st_nlink == 1
                and (item.st_dev, item.st_ino, item.st_size, item.st_ctime_ns, item.st_mtime_ns)
                == payload.file_identity,
                "Terminal payload changed before disposal",
            )
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def cleanup(self, run: Run) -> None:
        dependents = self.registry.resource_release_inputs(run)
        environment = Environment(self.root, run)
        resource = environment.reconcile()
        require(
            run.result_id is not None
            and ready_result(self.root, run.id, result_id=run.result_id, observed=run) is not None,
            "Run receipt is missing",
        )
        if resource is None:
            self.registry.confirm_resource_absence(run, dependents)
            groups = self._worker_groups.pop(run.id, None)
            if groups is not None:
                groups.close()
            return
        require(
            isinstance(resource, (Container, SandboxResource)) and resource.id == run.resource_id,
            "Cleanup requires the exact remote resource",
        )
        if run.delete_requested:
            reason = (
                "Waiting for confirmed resource removal"
                if run.delete_acknowledged
                else "Resource deletion outcome needs reconciliation"
            )
            if run.reason != reason:
                self.update(run, reason=reason)
            return
        run = self.registry.begin_resource_deletion(run, dependents)
        if isinstance(resource, Container):
            assert environment.engine is not None
            stopped = environment.engine.stop(resource) if resource.running else resource
            metrics = {
                **run.metrics,
                "exit_code": stopped.exit_code,
                "oom_killed": stopped.oom_killed,
            }
            run = self.update(run, metrics=metrics)
            environment.engine.remove(stopped)
        else:
            assert isinstance(resource, SandboxResource) and environment.sandbox is not None
            environment.sandbox.remove(resource)
        self.registry.acknowledge_resource_deletion(run)

    def deliver_answer(
        self, run: Run, environment: Environment, resource: Resource | None = None
    ) -> None:
        assert run.answer is not None
        if isinstance(resource, SandboxResource):
            if not run.start_confirmed or run.stop_reason or run.question is None:
                return
            if run.question.id != run.answer.question:
                return
            assert environment.sandbox is not None
            environment.sandbox.write_file(
                resource,
                f"{SCRATCH}/answer.json",
                run.answer.model_dump_json().encode(),
                checkpoint=lambda: self.checkpoint_answer(run),
            )
        else:
            self.checkpoint_answer(run)
            atomic_json(environment.directory / "answer.json", run.answer.model_dump(mode="json"))


def owner_answer(run: Run, question: str) -> Answer | None:
    if run.answer is not None and run.answer.question == question:
        return run.answer
    return run.owner_answer_history.get(question)


def answer(registry: Registry, run_id: str, reply: Answer) -> Run:
    def record(run: Run) -> Run:
        if run.pilot_bundle_sha256 is not None or run.intake is not None:
            require(
                not any(question.id == reply.question for question in run.questions),
                "Question identity is ambiguous",
            )
        if previous := owner_answer(run, reply.question):
            require(previous == reply, "This question already has another answer")
            return run
        if reply.question in run.question_expiries:
            return run
        require(
            run.question is not None and run.question.id == reply.question,
            "Question is no longer open for this run",
        )
        require(
            run.operation == "owner" and not run.stop_reason,
            "Run is no longer waiting for the owner",
        )
        assert run.question is not None
        require(
            not reply.authorize_failure or run.question.purpose == "final-failure",
            "Question did not ask to close the run",
        )
        now = time.time()
        if expiry := run.owner_expiry(now):
            return run.queue_expiry(expiry)
        history = dict(run.owner_answer_history)
        if run.answer is not None:
            history[run.answer.question] = run.answer
        return run.model_copy(
            update={"answer": reply, "answer_at": now, "owner_answer_history": history}
        )

    run = registry.change(run_id, record)
    if reply.question in run.question_expiries:
        raise AnswerExpired(TIMEOUT_REASON)
    return run


def _lock_path(root: Path) -> Path:
    return storage_file(root, f"{MEMORY}/host.lock", control=True)


def _wake_path(root: Path) -> Path:
    return storage_file(root, f"{MEMORY}/wake.lock", control=True)


def _try_host_lock(root: Path, owner: ExitStack | None = None) -> bool:
    # A readiness probe briefly owns host.lock. Release it before another starter
    # can mistake the probe for a running Host. A real owner keeps its own lease.
    gate = storage_file(root, f"{MEMORY}/host-start.lock", control=True)
    with lock(gate, wait=True), ExitStack() as probe:
        holder = owner if owner is not None else probe
        try:
            holder.enter_context(lock(_lock_path(root)))
        except Invalid as exc:
            cause = exc.__cause__
            # Windows reports a contested nonblocking byte lock as EACCES.
            if isinstance(cause, BlockingIOError) or (
                sys.platform == "win32"
                and isinstance(cause, OSError)
                and cause.errno == errno.EACCES
            ):
                return False
            raise
        return True


def serve(root: Path, *, persistent: bool = False) -> None:
    with runtime_use(root):
        _serve_owned(root, persistent=persistent)


def _serve_owned(root: Path, *, persistent: bool) -> None:
    service = require_owner(root)
    host = Host(root)
    if locations := bound_project_locations(root):
        require(
            not persistent and not service, "Installed Control requires a personal Local checkout"
        )
        generation = launch_generation(locations.installation)
        require_installed_interpreter(locations.installation)
        expected = os.environ.get(CONTROL_BOOTSTRAP)
        require(
            expected is None or expected == f"{locations.project.local_id}:{generation}",
            "Control launch project or generation changed",
        )
        # Publish readiness through host.lock only after initialization can succeed.
        host.registry.project_id(create=True)
    else:
        require(service == persistent, "Use systemd for the installed Control service")
    with ExitStack() as ownership:
        if not _try_host_lock(root, ownership):
            require(not persistent, "A Control process already owns the factory")
            return
        host._acquire_owned_session()
        if locations is None:
            host.registry.project_id(create=True)
        if persistent:
            host.serve(persistent=True)
            return
        while True:
            host.serve()
            with lock(_wake_path(root), wait=True):
                if not (
                    host.has_pending_work(host.registry.list(open_only=True))
                    or host.registry.pending_publication()
                ):
                    ownership.close()
                    return


def _host_command(root: Path) -> tuple[list[str], dict[str, str] | None]:
    locations = bound_project_locations(root)
    if locations is None:
        return [str(root / LAUNCHER), "runs", "serve"], None
    launcher = installed_launcher(locations.installation)
    env = installed_launch_environment(root)
    generation = launch_generation(locations.installation)
    env[CONTROL_BOOTSTRAP] = f"{locations.project.local_id}:{generation}"
    return [str(launcher), "runs", "--workspace", str(root), "serve"], env


def _spawn_host[T](
    root: Path,
    argv: list[str],
    env: dict[str, str] | None,
    start: Callable[..., T],
    leases: tuple[int, ...] = (),
) -> T:
    log = storage_file(root, f"{MEMORY}/host.log", control=True)
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with log.open("ab") as output:
        return start(
            argv,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
            **({"pass_fds": leases} if leases else {}),
        )


def _host_running(root: Path) -> bool:
    return not _try_host_lock(root)


@contextmanager
def installed_registration(root: Path) -> Iterator[None]:
    """Keep a confirmed host available until the installed request is durable."""
    require(
        bound_project_locations(root) is not None and not require_owner(root),
        "Installed Control requires a personal Local checkout",
    )
    with runtime_use(root) as leases, lock(_wake_path(root), wait=True):
        argv, env = _host_command(root)
        if not _host_running(root):
            child = _spawn_host(root, argv, env, subprocess.Popen, leases)
            deadline = time.monotonic() + 15
            while not _host_running(root):
                require(
                    child.poll() is None and time.monotonic() < deadline,
                    "Control did not start. Inspect the installed project host.log and retry submission.",
                )
                time.sleep(0.025)
        yield


def wake(root: Path, start: Callable[..., object] = subprocess.Popen) -> None:
    if require_owner(root):
        require(
            bound_project_locations(root) is None,
            "Installed Control requires a personal Local checkout",
        )
        return
    with runtime_use(root) as leases, lock(_wake_path(root), wait=True):
        argv, env = _host_command(root)
        _spawn_host(root, argv, env, start, leases)
