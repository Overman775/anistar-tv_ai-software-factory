"""Exercise the shared SQLite admission and persistent request identity."""

import asyncio
import io
import json
import os
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import (
    ExitStack,
    asynccontextmanager,
    chdir,
    closing,
    contextmanager,
    nullcontext,
    redirect_stdout,
)
from contextvars import copy_context
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from threading import Barrier, Event, Semaphore
from typing import IO, Any, Literal, Never
from unittest.mock import MagicMock, create_autospec, patch

import pytest
import yaml

from factory.cli import main
from factory.contracts.admission import (
    WorkerAdmission,
    WorkerBinding,
    WorkerEvidence,
    WorkerScope,
    WorkerTicket,
)
from factory.contracts.runs import (
    CallContext,
    FactPage,
    FactSource,
    LedgerFact,
    RunAddress,
    RunUpdate,
    ledger_source_id,
)
from factory.control.admission import observe_worker
from factory.control.observations import Observations
from factory.database.provider import current_database
from factory.database.sqlite import artifacts, graph_documents
from factory.database.sqlite import isolated_run_registry as registry_module
from factory.database.sqlite.isolated_run_registry import (
    Registry,
    StaleCheckpoint,
    _bind_result,
    _receipt_authority,
    _store,
    append_final_facts,
)
from factory.database.sqlite.workflow_db import DATABASE, database, read_only
from factory.isolated_runs import observation_transport, receiver_commands, receiver_read
from factory.isolated_runs.archive_files import (
    AbsentGit,
    JournalEvidence,
    ReceiptGit,
    ReceiptWaits,
    ResultReceipt,
)
from factory.isolated_runs.binding import CONTROL, Binding, Lease, read_binding, worker_ticket
from factory.isolated_runs.contracts import (
    TIMEOUT_REASON,
    Answer,
    Base,
    BranchDelivery,
    CollectionGrant,
    CollectReceipt,
    CollectRequest,
    ExpiryReceipt,
    FrozenIntake,
    JournalStatus,
    NodeStatus,
    ObserverReservation,
    PilotQuestionView,
    Question,
    QuestionExpiry,
    Request,
    Result,
    Run,
    TerminalObserveRequest,
    WaitReason,
)
from factory.isolated_runs.diagnostics import _assessment, live_status, recover_run
from factory.isolated_runs.docker import (
    SCRATCH,
    WORKSPACE,
    Container,
    DockerAdapter,
    DockerExecInspection,
)
from factory.isolated_runs.environment import (
    CollectedFile,
    Environment,
    Resource,
    SandboxLost,
    _CollectOperation,
)
from factory.isolated_runs.history import accept_result, ready_result, retro_summary
from factory.isolated_runs.host import (
    Host,
    _binding_key,
    _LiveRun,
    _LiveWork,
    _lock_path,
    answer,
    serve,
    wake,
)
from factory.isolated_runs.hosts import HostTarget, SandboxQualificationProfile, select_host
from factory.isolated_runs.observation_sessions import (
    ObservationReader,
    ObservationSessions,
    PendingFrame,
    RecordExecution,
    Session,
)
from factory.isolated_runs.observation_stream import (
    End,
    EndFrame,
    ErrorCode,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
    PageFrame,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
)
from factory.isolated_runs.observation_transport import ObservationRetirementUnknown, ReceiverOutput
from factory.isolated_runs.observer import (
    local_observer_fd,
    lock_observer_file,
    supervised_observer,
)
from factory.isolated_runs.opensandbox import (
    OpenSandboxAccessError,
    OpenSandboxAdapter,
    OpenSandboxCreateRejected,
    OpenSandboxCreateUnknown,
    OpenSandboxUnavailable,
    SandboxResource,
)
from factory.isolated_runs.probe_deadline import time_left
from factory.isolated_runs.project import git
from factory.isolated_runs.receiver_lifecycle import recover_managed_receiver, remote_start
from factory.isolated_runs.receiver_lifecycle import stop as stop_receiver
from factory.isolated_runs.receiver_prepare import preflight
from factory.isolated_runs.receiver_read import observation_process, settled_review_workers
from factory.isolated_runs.receiver_read import observe as read_observation
from factory.isolated_runs.receiver_records import (
    Observation,
    ObservationView,
    Process,
    RecoveryReceipt,
    RoleRoute,
    StartReceipt,
)
from factory.isolated_runs.sandbox_qualification import SandboxQualification
from factory.isolated_runs.scheduler import Reachability, WorkSlots
from factory.locations import CopyGrant, physical_checkout
from factory.paths import FACTORY_ROOT
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.runtime import teacher, workflow_config
from factory.runtime.contracts import LockedGraph, Model, agent_key
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    ARTIFACT_PAGE_BYTES,
    Artifact,
    ArtifactDeferred,
    ArtifactDocument,
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
    Descriptor,
)
from factory.runtime.implement_runtime import AttemptAddress, CessationObservation
from factory.runtime.scheduling.intake import configure_verifier
from factory.runtime.transport.streams import ProviderPause
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity, lock
from factory.runtime.workflow_graph import expand_intake_checks
from factory.runtime.workflow_sources import lock_source
from tests.factory.control.fixtures import saved_facts
from tests.factory.isolated_runs.local_capacity import (
    exclusive_installed_local_capacity as exclusive_installed_local_capacity,
)
from tests.factory.isolated_runs.test_installed_profiles import _run as detached_run
from tests.factory.runtime.workflow_fixture import WorkflowFixture

BASE = "a" * 40
ACCEPTED = "b" * 40
GRAPH = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text(encoding="utf-8")


def bind_fixture_receipt(root: Path, run: Run) -> ResultReceipt:
    """Set up an already accepted fixture for tests of later scheduling effects."""
    assert run.result is not None
    with database(root, control=True) as db:
        db.execute("BEGIN IMMEDIATE")
        owner, accepted = _receipt_authority(db, run)
        receipt = ResultReceipt(
            owner=owner,
            input=accepted,
            result=run.result,
            evidence=JournalEvidence(
                seal="f" * 64,
                inventory_digest="1" * 64,
                packet_digest="2" * 64,
                lessons_digest="3" * 64,
            ),
            git=ReceiptGit(kind="accepted", base=BASE, head=run.result.accepted_sha, tree=BASE)
            if run.result.accepted_sha is not None
            else AbsentGit(reason="Synthetic fixture"),
            waits=ReceiptWaits(run_intervals=(), worker_intervals_by_dispatch={}),
        )
        _store(db, _bind_result(db, run, receipt))
    return receipt


@pytest.mark.level("integration")
class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch).resolve(strict=True)
        self.registry = Registry(self.root)

    def request(self, number: int, *, predecessor: str | None = None) -> Run:
        request = Request(key=str(number), task="task", predecessor=predecessor)
        return Run(
            id=f"run-{number:012x}",
            request=request,
            definition=GRAPH,
            definition_sha256=digest(GRAPH.encode("utf-8")),
            config_path=".factory/factory.yaml",
            profile_id="registry-fixture",
            collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
            mode="container" if number % 2 else "worktree",
            stage="queued",
            created_at=float(number),
            base=Base(commit=BASE, branch="main") if predecessor is None else None,
            predecessor=predecessor,
        )

    def submit(self, run: Run) -> Run:
        default_collection = CollectionGrant(allowed=False, policy_sha256="0" * 64)
        if (
            run.profile_id == "registry-fixture"
            and run.collection == default_collection
            and run.intake is not None
        ):
            approval = run.detached_approval
            policy = (
                approval.owner_policy_sha256 if approval is not None else run.intake.policy_sha256
            )
            run = run.model_copy(
                update={
                    "collection": default_collection.model_copy(update={"policy_sha256": policy})
                }
            )
        return self.registry.submit(run.request, run.config_path, lambda: run)

    def _started_worktree(self, number: int) -> tuple[Run, Environment, Path]:
        workspace = self.root / f"checkout-{number}"
        workspace.mkdir()
        run = self.submit(
            self.request(number)
            .transition("admitted", reserved=True, resource_id=str(workspace))
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0)
        )
        environment = Environment(self.root, run)
        atomic_json(
            environment.directory / "start.json",
            Binding(
                run_id=run.id,
                workspace=str(workspace),
                config_path=run.config_path,
                task="fixture",
                mode="worktree",
            ).model_dump(mode="json"),
        )
        return run, environment, workspace

    @pytest.mark.usefixtures("exclusive_installed_local_capacity")
    def test_host_commands_and_closure_while_two_readers_and_a_file_are_held(self) -> None:
        first, one, _ = self._started_worktree(2)
        second, two, _ = self._started_worktree(4)
        reader_ids: list[str] = []
        reading = Event()
        transferring, cancelled_file, release_file = Event(), Event(), Event()
        stop_effect, reply_lost = Event(), Event()
        effect_at: float | None = None
        actions: list[tuple[str, str]] = []

        class HeldReader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("held observer must be cancelled")

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[HeldReader]:
            reader_ids.append(request.source.address.run_id)
            if len(reader_ids) == 2:
                reading.set()
            yield HeldReader()

        async def collect() -> None:
            transferring.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled_file.set()
                while not release_file.is_set():
                    await asyncio.sleep(0.001)

        def reconcile(environment: Environment) -> Path:
            assert environment.run.resource_id is not None
            return Path(environment.run.resource_id)

        def command(
            environment: Environment,
            resource: Resource,
            action: str,
            *args: str,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            nonlocal effect_at
            self.assertEqual(str(resource), environment.run.resource_id)
            actions.append((environment.run.id, action))
            if checkpoint is not None:
                checkpoint()
            if action == "observe":
                return read_observation(environment.directory).model_dump_json()
            self.assertEqual(
                (environment.run.id, action, args), (first.id, "stop", ("fixture stop",))
            )
            stop_receiver(environment.directory, args[0])
            self.assertTrue((one.directory / "stop.json").is_file())
            effect_at = time.monotonic()
            reply_lost.set()
            stop_effect.set()
            raise OSError("fixture lost stop reply after effect")

        host = Host(self.root, open_observation=open_reader)
        deliver = host.deliver_answer
        answer_attempts: list[str] = []

        def local_delivery(current: Run, environment: Environment, resource: Resource) -> None:
            answer_attempts.append(current.id)
            if len(answer_attempts) == 1:
                raise OSError("fixture synchronous failure before answer publication")
            deliver(current, environment, resource)

        with (
            ObservationSessions(open_reader, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 2) as checks,
            WorkSlots[str, None]("test-metrics", 2) as metrics,
            WorkSlots[str, None]("test-worker", 2) as workers,
            WorkSlots[str, None]("test-command", 2) as commands,
            patch.object(host, "deliver_answer", side_effect=local_delivery),
            patch.object(Environment, "reconcile", autospec=True, side_effect=reconcile),
            patch.object(Environment, "call", autospec=True, side_effect=command),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(
                    live, self.registry.list(open_only=True), 1, time.monotonic()
                )

            try:
                self._await_host(lambda: reading.is_set(), turn)
                self.assertCountEqual(reader_ids, [first.id, second.id])
                session = live.runs[first.id].session
                assert session is not None
                self.assertTrue(sessions.start_file(session, collect))
                self.assertTrue(transferring.wait(0.5))
                self.assertFalse(sessions.start_file(session, collect))

                question = Question(id="question-fixture", text="Continue?", opened_at=time.time())
                waiting = self.registry.change(
                    second.id,
                    lambda current: current.transition(
                        "question", question=question, question_at=question.opened_at
                    ),
                )
                answer(self.registry, waiting.id, Answer(question=question.id, text="yes"))
                self.registry.stop(first.id, "fixture stop")
                offered = time.monotonic()
                turn()
                self.assertTrue(stop_effect.wait(0.1), "stop was starved by reader or file")
                resumed_at = time.monotonic()
                self.assertTrue(reply_lost.is_set())
                assert effect_at is not None
                print(f"stop effect={effect_at - offered:.6f}s caller={resumed_at - offered:.6f}s")
                self.assertLess(effect_at - offered, 0.1)
                self._await_host(lambda: (two.directory / "answer.json").is_file(), turn)
                self.assertEqual(
                    json.loads((two.directory / "answer.json").read_bytes())["text"], "yes"
                )
                self.assertEqual(answer_attempts, [second.id, second.id])
                self._await_host(
                    lambda: (
                        (pending := self.registry.get(second.id).owner_answer_delivery) is not None
                        and pending.confirmed
                    ),
                    turn,
                )
                self.assertTrue(cancelled_file.wait(0.5))
                self._await_host(lambda: self.registry.get(first.id).operation == "archive", turn)
                self.assertIn(first.id, turn(), "file had not crossed closure barrier")
                self.assertFalse(release_file.is_set())
                self.assertEqual(sum(action == "stop" for _, action in actions), 1)
                latest = self.registry.get(first.id)
                self.assertTrue(latest.stop_applied)
                self.assertTrue(latest.reserved)
            finally:
                release_file.set()
            self._await_host(lambda: first.id not in live.runs, turn)

    @staticmethod
    def _await_host(predicate: Callable[[], bool], turn: Callable[[], object]) -> None:
        until = time.monotonic() + 2
        while not predicate():
            if time.monotonic() >= until:
                raise AssertionError("fixture did not reach its expected state")
            turn()
            time.sleep(0.005)

    def test_frame_turn_defers_artifact_read_until_a_file_slot_is_free(self) -> None:
        entries = [self._started_worktree(i) for i in (2, 4, 6)]
        run, env, path = entries[-1]
        host = Host(self.root)
        release = asyncio.Event()

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("held reader must be cancelled")

        @asynccontextmanager
        async def opener(*_args: object, **_kwargs: object) -> AsyncIterator[Reader]:
            yield Reader()

        async def hold(gate: asyncio.Event) -> None:
            await gate.wait()

        with (
            ObservationSessions(opener, self.registry) as sessions,
            patch.object(
                host.registry, "artifact_checkpoint", wraps=host.registry.artifact_checkpoint
            ) as read,
            patch.object(host, "_collect_live_file") as collect,
        ):
            first, second, third = [sessions.open(p, e.fact_source(p)) for _, e, p in entries]
            assert first and second and third
            self.assertTrue(sessions.start_file(first, lambda: hold(release)))
            self.assertTrue(sessions.start_file(second, lambda: hold(asyncio.Event())))
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            state = _LiveRun(_binding_key(run), session=third, artifact_head=1)
            for poll_due in (False, True):
                live.poll_due = poll_due
                host._receive_live(live, state, run, env, path, time.monotonic())
            read.assert_not_called()
            collect.assert_not_called()
            sessions._loop.call_soon_threadsafe(release.set)
            first.futures()[-1].result(timeout=2)
            self.assertTrue(first.file_result())
            host._receive_live(live, state, run, env, path, time.monotonic())
            third.futures()[-1].result(timeout=2)
            read.assert_called_once_with(third.source)
            collect.assert_awaited_once()

    @staticmethod
    async def _commit_attachment(
        host: Host,
        session: Session,
        before: registry_module.ArtifactCheckpoint,
        window: ArtifactRange,
    ) -> tuple[int, bool]:
        run_id = session.source.address.run_id
        path = f".factory/memory/history/{run_id}/{window.start}"
        descriptor = Descriptor(path, "attachment", None, None, digest(b"x"), None, 1)
        entry = ArtifactEntry(window.start, descriptor)
        page = ArtifactPage(run_id, window, window.until, (entry,))
        return await host._commit_live_file(session, before, window, page, io.BytesIO(b"x"))

    def test_file_slots_rotate_across_busy_wakes_and_quiet_backlogs(self) -> None:
        entries = [self._started_worktree(i) for i in (2, 4, 6)]
        runs = [run for run, _, _ in entries]
        host = Host(self.root)
        idle = MagicMock()
        idle.take.return_value = None
        gates: dict[Session, asyncio.Event] = {}

        async def collect(
            _environment: Environment,
            _resource: Resource,
            session: Session,
            before: registry_module.ArtifactCheckpoint,
            window: ArtifactRange,
            completed: Future[tuple[int, bool]],
        ) -> None:
            await gates[session].wait()
            completed.set_result(await self._commit_attachment(host, session, before, window))

        with (
            ObservationSessions(MagicMock(), self.registry, clock=lambda: 1.0) as sessions,
            patch.object(Session, "start"),  # Inject frames synchronously at each wake.
            patch.object(host, "_collect_live_file", side_effect=collect),
        ):
            live = _LiveWork(sessions, idle, idle, idle, idle)
            for run, env, path in entries:
                session = sessions.open(path, env.fact_source(path))
                assert session is not None
                gates[session] = asyncio.Event()
                live.runs[run.id] = _LiveRun(
                    _binding_key(run),
                    session=session,
                    route=(env, path),
                    verified_until=2,
                    reconcile_at=2,
                    artifact_head=64,
                )
            readers = list(gates)

            def wake(producers: list[Session], position: int) -> None:
                live.poll_due = False
                for reader in producers:
                    fact = LedgerFact(
                        source_id=ledger_source_id(reader.source.address.run_id, position),
                        kind="reserved",
                        data={"at": position},
                    )
                    page = FactPage(start=position, head=position + 1, facts=(fact,))
                    frame = PageFrame(seq=position + 2, kind="page", payload=page)
                    reader._pending = PendingFrame(frame, 1.0)
                host._service_live(live, runs, 2, 1.0)

            def finish(reader: Session) -> None:
                sessions._loop.call_soon_threadsafe(gates[reader].set)
                reader.futures()[-1].result(timeout=2)
                gates[reader] = asyncio.Event()

            def finish_pair() -> None:
                active = [s for s in readers if s.file_running]
                self.assertEqual(len(active), 2)
                for reader in active:
                    finish(reader)

            # Both slots stay busy over two early wakes between polls.
            for position in (0, 2, 4):
                live.poll_due = True
                host._service_live(live, runs, 2, 1.0)
                wake(readers, position)
                wake(readers, position + 1)
                finish_pair()
            reopened = Registry(self.root)

            def positions() -> list[int]:
                return [reopened.artifact_checkpoint(s.source).next_artifact for s in readers]

            self.assertEqual(positions(), [2, 2, 2])

            # Slots now free up between wakes. The third reader has no new frames.
            for position in (6, 7, 8):
                wake(readers[:2], position)
                finish_pair()
            self.assertEqual(positions(), [4, 4, 4])
            facts = [reopened.fact_checkpoint(s.source).next_fact for s in readers]
            self.assertEqual(facts, [9, 9, 6])

            # One transfer stays busy. The other finishes as its next frame is checked.
            wake(readers[:2], 9)
            waiting = next(s for s in readers if not s.file_running)
            fast = next(s for s in readers[:2] if s.file_running)

            def release_during_scan() -> bool:
                finish(fast)
                return Session.frame_pending(fast)

            with patch.object(fast, "frame_pending", side_effect=release_during_scan):
                wake([fast], 10)
            self.assertFalse(fast.file_running)
            wake([fast], 11)
            self.assertTrue(waiting.file_running)
            finish_pair()
            self.assertEqual(positions(), [5, 5, 5])

    def test_file_result_retains_unproved_execution_and_still_offers_stop(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        opened: list[str] = []
        attempts = 0
        stopped = Event()

        class IdleReader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("idle reader must be cancelled")

        @asynccontextmanager
        async def opener(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[IdleReader]:
            opened.append(request.source.address.run_id)
            yield IdleReader()

        @asynccontextmanager
        async def collect(*_args: object) -> AsyncIterator[CollectedFile]:
            nonlocal attempts
            attempts += 1

            def fail() -> Never:
                if attempts == 1:
                    raise OSError("ordinary fixture disconnect")
                raise ObservationRetirementUnknown()

            yield fail()

        def command(
            _resource: Resource,
            action: str,
            *args: str,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            if checkpoint:
                checkpoint()
            if action == "observe":
                return read_observation(environment.directory).model_dump_json()
            self.assertEqual(action, "stop")
            response = stop_receiver(environment.directory, args[0])
            stopped.set()
            return response.model_dump_json()

        host = Host(self.root, open_observation=opener)
        with (
            ExitStack() as readers,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(host, "_verify_live_resource", return_value=(environment, workspace)),
            patch.object(environment, "collect", side_effect=collect),
            patch.object(Environment, "reconcile", return_value=workspace),
            patch.object(Environment, "call", side_effect=command),
        ):
            sessions = readers.enter_context(ObservationSessions(opener, self.registry))
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(
                    live, self.registry.list(open_only=True), 0, time.monotonic()
                )

            self._await_host(lambda: len(opened) == 1, turn)
            state = live.runs[run.id]
            state.artifact_head = 1
            self._await_host(lambda: state.retirement_pending, turn)
            self.assertEqual(2, attempts)
            self.assertEqual([run.id, run.id], opened)
            session = state.session
            assert session is not None
            with self.assertRaises(ObservationRetirementUnknown):
                session.file_result()
            with self.assertRaises(ObservationRetirementUnknown):
                sessions.close(run.id)
            permit = self.registry.get(run.id).observer_pending
            self.assertEqual(permit, session.reservation)
            self.assertIsNotNone(Registry(self.root).get(run.id).observer_pending)
            source = session.source
            self.assertEqual(0, self.registry.artifact_checkpoint(source).next_artifact)
            self.assertEqual(0, self.registry.fact_checkpoint(source).next_fact)
            # Extra frame turns for a neighbor cannot prove this transfer has exited.
            live.poll_due = False
            with (
                patch.object(checks, "start", wraps=checks.start) as verify,
                patch.object(sessions, "close", wraps=sessions.close) as close,
            ):
                for _ in range(3):
                    turn()
                verify.assert_not_called()
                self.registry.stop(run.id, "fixture stop")
                turn()
                self.assertTrue(stopped.wait(0.1), "unproved file retirement starved stop")
                commands._jobs[run.id].result(timeout=2)
                self.assertTrue(self.registry.get(run.id).stop_applied)
                close.assert_not_called()
                live.poll_due = True
                turn()
                close.assert_called_once_with(run.id)
            self.assertEqual(permit, self.registry.get(run.id).observer_pending)
            with self.assertRaises(ObservationRetirementUnknown):
                readers.close()

    def test_terminal_collect_permit_holds_on_lost_init_and_unknown_known_execution(self) -> None:
        for number, execution, phase in (
            (2, None, "produce"),
            (4, "fixture-execution", "produce"),
            (6, "fixture-stat-execution", "stat"),
        ):
            with self.subTest(execution=execution, phase=phase):
                self._check_unproved_terminal_collect(number, execution, phase)

    def _check_unproved_terminal_collect(
        self, number: int, execution: str | None, phase: str
    ) -> None:
        run, _, workspace = self._started_worktree(number)
        result = Result(outcome="cancelled", reason="fixture sealed")
        run = self.registry.change(
            run.id,
            lambda item: item.model_copy(update={"stage": "archive", "result": result}),
        )
        environment = Environment(self.root, run)
        environment.directory.chmod(0o700)
        raw = environment.directory / "collect.bin"
        opening = environment.collection_request(workspace, result=result)

        async def unproved(
            _resource: Resource,
            _request: CollectRequest,
            _deadline: float,
            operation: _CollectOperation,
        ) -> CollectReceipt:
            operation.retirement_known = False
            assert operation.permit is not None
            if phase == "stat":
                producer = self.registry.record_terminal_collect_execution(
                    operation.permit, "retired-producer"
                )
                operation.permit = self.registry.reserve_terminal_stat(producer)
                self.assertIsNone(operation.permit.execution_id)
                with self.assertRaises(StaleCheckpoint):
                    self.registry.clear_terminal_collect(producer)
            if execution is not None:
                operation.permit = self.registry.record_terminal_collect_execution(
                    operation.permit, execution
                )
            raw.write_bytes(b"unproved output")
            raise ObservationRetirementUnknown()

        async def attempt() -> None:
            async with environment.collect(workspace, opening):
                self.fail("An unproved transfer must not expose an output")

        with patch.object(environment, "_collect_receipt", side_effect=unproved) as dispatch:
            with self.assertRaises(ObservationRetirementUnknown):
                asyncio.run(attempt())
            with self.assertRaisesRegex(Invalid, "no vacant permit"):
                asyncio.run(attempt())
        dispatch.assert_awaited_once()
        self.assertEqual(raw.read_bytes(), b"unproved output")
        reopened = Registry(self.root)
        pending = reopened.get(run.id).observer_pending
        assert pending is not None
        self.assertEqual(
            (
                pending.purpose,
                pending.nonce,
                pending.request_identity,
                pending.execution_id,
                pending.phase,
            ),
            ("terminal_collect", opening.request_id, opening.identity, execution, phase),
        )
        with self.assertRaises(StaleCheckpoint):
            reopened.clear_observer(pending)
        with self.assertRaises(StaleCheckpoint):
            reopened.clear_terminal_collect(pending.model_copy(update={"nonce": "e" * 32}))
        self.assertEqual(pending, reopened.get(run.id).observer_pending)
        with patch("factory.isolated_runs.host.Environment") as route:
            Host(self.root).tick(run, 0)
        route.assert_not_called()

    def test_retired_terminal_collect_clears_after_short_transfer_and_retries_fresh(self) -> None:
        run, _, workspace = self._started_worktree(2)
        result = Result(outcome="cancelled", reason="fixture sealed")
        run = self.registry.change(
            run.id, lambda item: item.model_copy(update={"stage": "archive", "result": result})
        )
        environment = Environment(self.root, run)
        environment.directory.chmod(0o700)
        raw = environment.directory / "collect.bin"
        original = b"synthetic closed payload"

        async def retired(
            _resource: Resource,
            request: CollectRequest,
            _deadline: float,
            operation: _CollectOperation,
        ) -> CollectReceipt:
            assert operation.permit is not None
            operation.retirement_known = False
            raw.write_bytes(payload)
            raw.chmod(0o600)
            operation.retirement_known = True
            return CollectReceipt(
                request=request.identity, size=len(original), sha256=digest(original)
            )

        async def attempt(opening: CollectRequest) -> bytes:
            async with environment.collect(workspace, opening) as output:
                self.assertIsNotNone(self.registry.get(run.id).observer_pending)
                return output.stream.read()

        opening = environment.collection_request(workspace, result=result)
        payload = original[:-1]
        with patch.object(environment, "_collect_receipt", side_effect=retired):
            with self.assertRaisesRegex(Invalid, "length differs"):
                asyncio.run(attempt(opening))
            self.assertIsNone(self.registry.get(run.id).observer_pending)
            self.assertFalse(raw.exists())
            payload = original
            recovered = environment.collection_request(workspace, result=result)
            self.assertNotEqual(opening.request_id, recovered.request_id)
            self.assertEqual(original, asyncio.run(attempt(recovered)))
        self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_sandbox_collect_keeps_only_unproved_local_transfer_scratch(self) -> None:
        target = HostTarget(name="fixture", origin="https://fixture.invalid", key_env="FIXTURE_KEY")
        run = self.request(1).model_copy(update={"target": target, "stage": "archive"})
        environment = Environment(self.root, run)
        stuck = _CollectOperation(None, retirement_known=False)
        with environment._collect_target(stuck) as retained:
            retained.write_bytes(b"partial transfer")
        retired = _CollectOperation(None)
        with environment._collect_target(retired) as removed:
            removed.write_bytes(b"discarded transfer")
        self.assertEqual(retained.read_bytes(), b"partial transfer")
        self.assertNotEqual(retained.parent, removed.parent)
        self.assertFalse(removed.parent.exists())

    def test_remote_live_status_never_launches_a_reader_across_a_terminal_transition(self) -> None:
        submitted = self.request(1)
        resource = Container(
            submitted.id, "a" * 64, "sha256:" + "b" * 64, True, "running", None, False
        )
        route = RoleRoute(dispatch_id="d" * 32, requested_model="fixture").model_dump(mode="json")
        run = self.submit(
            submitted.transition("admitted", reserved=True, resource_id=resource.id)
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0)
            .model_copy(update={"image_id": resource.image_id, "routes": (route,)})
        )
        terminal = Result(outcome="cancelled", reason="fixture terminal")

        def inspect_then_finish(_run_id: str, _resource_id: str) -> Container:
            self.registry.change(
                run.id,
                lambda current: current.model_copy(update={"stage": "archive", "result": terminal}),
            )
            return resource

        environment = Environment(self.root, run)
        assert environment.engine is not None
        with (
            patch("factory.isolated_runs.diagnostics.Environment", return_value=environment),
            patch.object(environment, "observe") as observe,
            patch.object(environment.engine, "inspect", return_value=resource) as inspect,
            patch.object(environment.engine, "remove") as remove,
        ):
            checked = live_status(self.root, run)["live"]
            assert isinstance(checked, dict)
            self.assertEqual(
                (checked["probe"], checked["probe_layer"], checked["receiver"]),
                ("ok", "provider", "unknown"),
            )
            self.assertEqual(checked["routes"], [route])
            self.assertEqual(checked["release"]["runtime_resource"]["state"], "held")
            self.assertEqual(self.registry.get(run.id), run)
            inspect.side_effect = inspect_then_finish
            stale = live_status(self.root, run)["live"]
            assert isinstance(stale, dict)
            self.assertEqual(stale["probe"], "stale")
            self.assertNotIn("routes", stale)
            self.assertEqual(self.registry.get(run.id).result, terminal)
            observe.assert_not_called()
            remove.assert_not_called()

    def test_local_live_status_keeps_its_bound_read(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        observation = Observation(
            process="alive", last_event="fixture-progress", last_progress_at=3.0
        )
        with (
            patch("factory.isolated_runs.diagnostics.Environment", return_value=environment),
            patch("factory.isolated_runs.diagnostics._resource", return_value=workspace),
            patch.object(environment, "observe", return_value=observation) as observe,
        ):
            checked = live_status(self.root, run)["live"]
        assert isinstance(checked, dict)
        self.assertEqual((checked["probe_layer"], checked["receiver"]), ("observer", "alive"))
        self.assertEqual(checked["last_event"], "fixture-progress")
        self.assertEqual(self.registry.get(run.id), run)
        observe.assert_called_once_with(workspace, live=True)

    def test_docker_terminal_observe_reserves_before_dispatch_and_holds_across_restart(
        self,
    ) -> None:
        class HostLost(BaseException):
            pass

        submitted = self.request(1)
        resource = Container(
            submitted.id,
            "a" * 64,
            "sha256:" + "b" * 64,
            True,
            "running",
            None,
            False,
            managed=True,
        )
        result = Result(outcome="cancelled", reason="fixture closed")
        run = self.submit(
            submitted.transition("admitted", reserved=True, resource_id=resource.id)
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0)
            .model_copy(
                update={
                    "stage": "archive",
                    "result": result,
                    "journal": submitted.id,
                    "image_id": resource.image_id,
                    "start_attempt_id": "c" * 32,
                    "start_confirmed": True,
                    "pilot_bundle_sha256": "d" * 64,
                }
            )
        )
        environment = Environment(self.root, run)
        environment.bind(WORKSPACE, resource_id=resource.id)
        assert environment.engine is not None
        host_lost = False

        async def run_foreground(
            output: ReceiverOutput,
            argv: tuple[str, ...],
            cwd: Path,
            _env: dict[str, str] | None,
            *,
            docker: bool,
        ) -> int:
            self.assertTrue(docker)
            self.assertEqual(cwd, self.root)
            self.assertEqual(argv[1:5], ("container", "exec", "--interactive", "--workdir"))
            self.assertEqual(argv[-4:-1], ("observe", SCRATCH, "terminal"))
            request = TerminalObserveRequest.model_validate_json(argv[-1])
            pending = Registry(self.root).get(run.id).observer_pending
            assert pending is not None
            self.assertEqual((pending.purpose, pending.phase), ("terminal_collect", "observe"))
            self.assertEqual(pending.source, request.source)
            self.assertEqual(
                (pending.nonce, pending.request_identity), (request.request_id, request.identity)
            )
            self.assertIsNone(pending.execution_id)
            output.started()
            if host_lost:
                raise HostLost()
            await output.stdout(
                Observation(run_id=run.id, process="exited", result=result)
                .model_dump_json()
                .encode()
            )
            output.retired()
            return 0

        with (
            patch.object(environment.engine, "_require", return_value=resource),
            patch(
                "factory.isolated_runs.environment.pipe_receiver", side_effect=run_foreground
            ) as pipe,
        ):
            self.assertEqual(environment.observe(resource, terminal=True).result, result)
            self.assertIsNone(self.registry.get(run.id).observer_pending)
            host_lost = True
            with (
                patch("factory.isolated_runs.host.Environment", return_value=environment),
                patch.object(environment, "reconcile", return_value=resource),
                self.assertRaises(HostLost),
            ):
                Host(self.root).tick(run, 0)
            with self.assertRaisesRegex(Invalid, "no vacant permit"):
                environment.observe(resource, terminal=True)
        self.assertEqual(pipe.await_count, 2)
        pending = Registry(self.root).get(run.id).observer_pending
        assert pending is not None
        with lock(_lock_path(self.root)), patch("factory.isolated_runs.host.Environment") as route:
            replacement = Host(self.root)
            replacement._acquire_owned_session()
            replacement.tick(run, 0)
        route.assert_not_called()
        held = self.registry.get(run.id)
        self.assertEqual(held.observer_pending, pending)
        self.assertIsNone(held.result_id)
        self.assertTrue(held.reserved)

    def test_inherited_docker_observer_clears_only_exact_reader_without_transfer(self) -> None:
        cases = ("missing id", "legacy id", "unknown exit", "changed resource", "transfer", "exit")
        clear = Registry.clear_inherited_docker_observer
        for number, case in enumerate(cases):
            with self.subTest(case=case):
                request = self.request(2 * number + 1)
                resource = Container(
                    request.id, f"{number:064x}", "sha256:" + "b" * 64, True, "running", None, False
                )
                run = self.submit(
                    request.transition("admitted", reserved=True, resource_id=resource.id)
                    .transition("ready", prepared_at=1.0, image_id=resource.image_id)
                    .transition("started", started_at=2.0)
                )
                environment = Environment(self.root, run)
                environment.bind(WORKSPACE, resource_id=resource.id)
                source = environment.fact_source(resource)
                permit, _ = self.registry.reserve_observer(source)
                if case != "missing id":
                    permit = self.registry.record_observer_execution(
                        permit,
                        "c" * 64,
                        docker_command_sha256=None if case == "legacy id" else "d" * 64,
                    )
                self.registry.apply_fact_page(
                    self.registry.fact_checkpoint(source),
                    source,
                    FactPage(
                        start=0,
                        head=1,
                        facts=(
                            LedgerFact(
                                source_id=ledger_source_id(run.id, 0),
                                kind="reserved",
                                data={"at": 1},
                            ),
                        ),
                    ),
                    session=nullcontext(),
                    observer=permit,
                )
                inspection = create_autospec(DockerExecInspection, instance=True)
                inspection.confirm_exit.return_value = case != "unknown exit"

                def clear_with_race(
                    registry: Registry,
                    observed: Run,
                    verified: ObserverReservation,
                    race: bool = case == "transfer",
                ) -> None:
                    if race:
                        registry.authorize_observer_transfer(verified)
                    clear(registry, observed, verified)

                with (
                    lock(_lock_path(self.root)),
                    patch.object(DockerAdapter, "observation_inspection", return_value=inspection),
                    patch.object(DockerAdapter, "inspect", return_value=resource) as inspect,
                    patch.object(Registry, "clear_inherited_docker_observer", clear_with_race),
                ):
                    host = Host(self.root)
                    host._acquire_owned_session()
                    if case == "changed resource":
                        inspect.side_effect = [resource, replace(resource, init_pid=7)]
                    host._reconcile_remote_observer(self.registry.get(run.id))
                if case in {"missing id", "legacy id"}:
                    inspection.confirm_exit.assert_not_awaited()
                else:
                    inspection.confirm_exit.assert_awaited_once_with(
                        resource.id, "c" * 64, "d" * 64
                    )
                pending = self.registry.get(run.id).observer_pending
                if case == "exit":
                    self.assertIsNone(pending)
                    replacement, position = self.registry.reserve_observer(source)
                    self.assertNotEqual(replacement.nonce, permit.nonce)
                    self.assertEqual(position, 1)
                else:
                    expected = permit
                    if case == "transfer":
                        expected = permit.model_copy(update={"no_transfer_authorized": False})
                    self.assertEqual(pending, expected)
                    with self.assertRaises(StaleCheckpoint):
                        self.registry.reserve_observer(source)

    def test_bounded_terminal_observe_holds_open_sandbox_execution_across_restart(self) -> None:
        target = HostTarget(name="fixture", origin="https://fixture.invalid", key_env="FIXTURE_KEY")
        result = Result(outcome="cancelled", reason="fixture closed")
        sample = self.request(1)
        run = self.submit(
            sample.transition("admitted", reserved=True, resource_id="fixture-remote")
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0)
            .model_copy(
                update={
                    "target": target,
                    "request": sample.request.model_copy(update={"host": target.name}),
                    "stage": "archive",
                    "result": result,
                    "image": "fixture-image",
                    "image_id": "a" * 64,
                    "platform": "linux/arm64",
                    "start_attempt_id": "b" * 32,
                    "start_confirmed": True,
                }
            )
        )
        resource = SandboxResource(
            id="fixture-remote",
            run_id=run.id,
            image="fixture-image",
            image_id="a" * 64,
            platform="linux/arm64",
            status="running",
        )
        sandbox = MagicMock(spec=OpenSandboxAdapter, project_id=self.registry.project_id())
        with (
            patch(
                "factory.isolated_runs.environment.connection_material",
                return_value=MagicMock(generation=None),
            ),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=sandbox),
        ):
            environment = Environment(self.root, run)

        lost = False

        async def finite(
            _resource: SandboxResource,
            raw: str,
            output: ReceiverOutput,
            *,
            runtime: str | None,
            deadline: float,
            record_execution: Callable[[str], Awaitable[None]] | None,
        ) -> int:
            self.assertEqual(_resource, resource)
            self.assertIsNone(runtime)
            self.assertGreater(deadline, time.monotonic())
            opening = TerminalObserveRequest.model_validate_json(raw)
            permit = self.registry.get(run.id).observer_pending
            assert permit is not None and record_execution is not None
            self.assertEqual(
                (
                    permit.purpose,
                    permit.phase,
                    permit.source,
                    permit.nonce,
                    permit.request_identity,
                ),
                (
                    "terminal_collect",
                    "observe",
                    opening.source,
                    opening.request_id,
                    opening.identity,
                ),
            )
            output.started()
            await record_execution("fixture-terminal-view")
            if lost:
                raise ObservationRetirementUnknown()
            await output.stdout(
                Observation(run_id=run.id, process="exited", result=result)
                .model_dump_json()
                .encode()
            )
            output.retired()
            return 0

        sandbox.execute_terminal_observe.side_effect = finite
        with patch.object(environment, "call") as ordinary:
            self.assertEqual(environment.observe(resource, terminal=True).result, result)
            self.assertIsNone(self.registry.get(run.id).observer_pending)
            lost = True
            with self.assertRaises(ObservationRetirementUnknown):
                environment.observe(resource, terminal=True)
            with self.assertRaisesRegex(Invalid, "no vacant permit"):
                environment.observe(resource, terminal=True)
        ordinary.assert_not_called()
        self.assertEqual(sandbox.execute_terminal_observe.await_count, 2)
        permit = Registry(self.root).get(run.id).observer_pending
        assert permit is not None
        self.assertEqual((permit.phase, permit.execution_id), ("observe", "fixture-terminal-view"))
        with patch("factory.isolated_runs.host.Environment") as route:
            Host(self.root).tick(run, 0)
        route.assert_not_called()

        # A current Host cannot use inherited-command recovery for its own submission.
        current_host = Host(self.root)
        current_host._owns_host_lock = True
        current = self.registry.get(run.id)
        self.assertFalse(current_host._reconcile_terminal_command(current, permit))
        sandbox.confirm_supervised_command_exit.assert_not_called()

        sandbox.confirm_supervised_command_exit.return_value = True
        sandbox.inspect.side_effect = [resource, replace(resource, id="replacement")]
        with (
            patch(
                "factory.isolated_runs.environment.connection_material",
                return_value=MagicMock(generation=None),
            ),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=sandbox),
        ):
            with lock(_lock_path(self.root)):
                replacement = Host(self.root)
                replacement._acquire_owned_session()
                self.assertFalse(replacement._reconcile_terminal_command(current, permit))
            self.assertEqual(self.registry.get(run.id).observer_pending, permit)
            sandbox.inspect.side_effect = None
            sandbox.inspect.return_value = resource
            with lock(_lock_path(self.root)):
                replacement = Host(self.root)
                replacement._acquire_owned_session()
                self.assertTrue(replacement._reconcile_terminal_command(current, permit))
        self.assertIsNone(self.registry.get(run.id).observer_pending)
        self.assertIsNone(self.registry.get(run.id).result_id)

    def _started_sandbox(self, number: int) -> tuple[Run, SandboxResource, FactSource]:
        target = HostTarget(name="fixture", origin="https://fixture.invalid", key_env="FIXTURE_KEY")
        queued = self.remote(number, target)
        assert queued.image is not None
        resource = SandboxResource(id=f"fixture-{number}", run_id=queued.id, image=queued.image)
        run = self.registry.change(
            queued.id,
            lambda current: (
                current.transition("admitted", reserved=True, resource_id=resource.id)
                .transition("ready", prepared_at=1.0)
                .transition(
                    "started", started_at=2.0, start_attempt_id="b" * 32, start_confirmed=True
                )
            ),
        )
        factory = self.registry.project_id()
        assert factory is not None
        return (
            run,
            resource,
            FactSource(
                address=RunAddress(factory_id=factory, run_id=run.id),
                resource_id=resource.id,
                start_attempt_id=run.start_attempt_id,
            ),
        )

    @contextmanager
    def _inspect_sandbox(
        self, resource: SandboxResource, source: FactSource
    ) -> Iterator[MagicMock]:
        sandbox = MagicMock(spec=OpenSandboxAdapter, project_id=source.address.factory_id)
        sandbox.inspect.return_value = resource
        sandbox.confirm_supervised_command_exit.return_value = True
        with (
            patch(
                "factory.isolated_runs.environment.connection_material",
                return_value=MagicMock(generation=None),
            ),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=sandbox),
        ):
            yield sandbox

    def test_inherited_sandbox_observer_resumes_from_the_committed_page(self) -> None:
        run, resource, source = self._started_sandbox(1)
        permit, _ = self.registry.reserve_observer(source)
        original = self.registry.record_observer_execution(permit, "old-observer")
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        self.registry.apply_fact_page(
            self.registry.fact_checkpoint(source),
            source,
            FactPage(start=0, head=1, facts=(fact,)),
            session=nullcontext(),
            observer=original,
        )
        opened: list[tuple[int, ObserverReservation]] = []

        class WaitingReader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                return None

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[WaitingReader]:
            await record_execution("new-observer")
            current = Registry(self.root).get(run.id).observer_pending
            assert current is not None
            opened.append((request.next_fact, current))
            yield WaitingReader()

        with lock(_lock_path(self.root)), self._inspect_sandbox(resource, source) as sandbox:
            host = Host(self.root)
            # A Host cannot recover a command it did not inherit under its ownership lock.
            host._owns_host_lock = True
            host._reconcile_remote_observer(self.registry.get(run.id))
            sandbox.confirm_supervised_command_exit.assert_not_awaited()
            host._acquire_owned_session()
            self.assertEqual(Registry(self.root).get(run.id).observer_pending, original)
            with (
                patch.object(host, "_open_runtime_observation", open_reader),
                patch.object(host, "_service_admission"),
                patch.object(host, "has_pending_work", return_value=False),
            ):
                host.serve()
            sandbox.confirm_supervised_command_exit.assert_awaited_once()
            args, kwargs = sandbox.confirm_supervised_command_exit.await_args
            self.assertEqual(args, (resource, "old-observer"))
            self.assertTrue(kwargs["wait"])
        self.assertEqual(len(opened), 1)
        position, successor = opened[0]
        self.assertEqual(position, 1)
        self.assertNotEqual(successor.nonce, original.nonce)
        self.assertEqual(successor.execution_id, "new-observer")
        self.assertTrue(successor.no_transfer_authorized)
        self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 1)
        self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_inherited_sandbox_observer_holds_without_exact_no_transfer_proof(self) -> None:
        for number, case in enumerate(("missing execution", "pre-change", "possible transfer"), 1):
            with self.subTest(case=case):
                run, resource, source = self._started_sandbox(number)
                permit, _ = self.registry.reserve_observer(source)
                if case != "missing execution":
                    permit = self.registry.record_observer_execution(permit, "old-observer")
                if case == "pre-change":
                    record = json.loads(self.registry.get(run.id).model_dump_json())
                    del record["observer_pending"]["no_transfer_authorized"]
                    with database(self.root, control=True) as db:
                        db.execute(
                            "UPDATE isolated_runs SET record=? WHERE run_id=?",
                            (json.dumps(record), run.id),
                        )
                    old = Registry(self.root).get(run.id).observer_pending
                    assert old is not None
                    permit = old
                    self.assertFalse(permit.no_transfer_authorized)
                if case == "possible transfer":
                    permit = self.registry.authorize_observer_transfer(permit)
                with (
                    lock(_lock_path(self.root)),
                    self._inspect_sandbox(resource, source) as sandbox,
                ):
                    host = Host(self.root)
                    host._acquire_owned_session()
                    host._reconcile_remote_observer(self.registry.get(run.id))
                    sandbox.confirm_supervised_command_exit.assert_not_awaited()
                    self.assertEqual(Registry(self.root).get(run.id).observer_pending, permit)
                    with self.assertRaises(StaleCheckpoint):
                        self.registry.reserve_observer(source)
                    cleaning = self.registry.change(
                        run.id,
                        lambda current: current.model_copy(
                            update={
                                "stage": "cleanup",
                                "result": Result(outcome="cancelled", reason="fixture stop"),
                            }
                        ),
                    )
                    bind_fixture_receipt(self.root, cleaning)
                    with self.assertRaisesRegex(Invalid, "Observation retirement is unproved"):
                        host.cleanup(self.registry.get(run.id))
                    sandbox.inspect.assert_not_called()
                    sandbox.remove.assert_not_called()
                    self.assertFalse(self.registry.get(run.id).delete_requested)

    def test_inherited_sandbox_observer_rejects_changed_image_or_platform_before_probe(
        self,
    ) -> None:
        changes = {"image": "another-image", "image_id": "a" * 64, "platform": "linux/amd64"}
        for number, (name, changed) in enumerate(changes.items(), 1):
            with self.subTest(binding=name):

                def revise(current: Run, field: str = name, value: str = changed) -> Run:
                    return current.model_copy(update={field: value})

                run, resource, source = self._started_sandbox(number)
                permit, _ = self.registry.reserve_observer(source)
                permit = self.registry.record_observer_execution(permit, "old-observer")
                with (
                    lock(_lock_path(self.root)),
                    self._inspect_sandbox(resource, source) as sandbox,
                ):
                    host = Host(self.root)
                    host._acquire_owned_session()
                    revised = self.registry.change(run.id, revise)
                    host._reconcile_remote_observer(revised)
                    sandbox.inspect.assert_not_called()
                    sandbox.confirm_supervised_command_exit.assert_not_awaited()
                self.assertEqual(Registry(self.root).get(run.id).observer_pending, permit)

    def test_inherited_sandbox_observer_compares_full_permit_after_exit_proof(self) -> None:
        run, resource, source = self._started_sandbox(1)
        permit, _ = self.registry.reserve_observer(source)
        original = self.registry.record_observer_execution(permit, "old-observer")
        clear = Registry.clear_inherited_sandbox_command

        def authorize_before_cas(
            registry: Registry, observed: Run, checked: ObserverReservation
        ) -> None:
            self.assertEqual(checked, original)
            registry.authorize_observer_transfer(original)
            clear(registry, observed, checked)

        with (
            lock(_lock_path(self.root)),
            self._inspect_sandbox(resource, source) as sandbox,
            patch.object(Registry, "clear_inherited_sandbox_command", authorize_before_cas),
        ):
            host = Host(self.root)
            host._acquire_owned_session()
            host._reconcile_remote_observer(self.registry.get(run.id))
            sandbox.confirm_supervised_command_exit.assert_awaited_once()
        self.assertEqual(
            Registry(self.root).get(run.id).observer_pending,
            original.model_copy(update={"no_transfer_authorized": False}),
        )
        with self.assertRaises(StaleCheckpoint):
            self.registry.reserve_observer(source)

    def test_sandbox_observer_clear_rejects_pre_execution_and_pre_transfer_snapshots(self) -> None:
        run, _, source = self._started_sandbox(1)
        unopened, _ = self.registry.reserve_observer(source)
        known = self.registry.record_observer_execution(unopened, "active-observer")
        with self.assertRaises(StaleCheckpoint):
            self.registry.clear_observer(unopened)
        active = self.registry.authorize_observer_transfer(known)
        with self.assertRaises(StaleCheckpoint):
            self.registry.clear_observer(known)
        self.assertEqual(Registry(self.root).get(run.id).observer_pending, active)
        self.registry.clear_observer(active)
        self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_rotated_docker_reader_binds_before_collecting_backlog(self) -> None:
        self._check_rotated_reader_backlog(detached_run(False))

    def test_rotated_docker_reader_requires_command_digest_before_transfer(self) -> None:
        self._check_rotated_reader_backlog(detached_run(False), proof="id_only")

    def test_rotated_sandbox_reader_binds_before_collecting_backlog(self) -> None:
        self._check_rotated_reader_backlog(detached_run(True))

    def test_source_docker_rotation_waits_for_optional_inspection(self) -> None:
        self._check_rotated_reader_backlog(self.request(1))

    def test_source_docker_rotation_collects_without_inspection(self) -> None:
        self._check_rotated_reader_backlog(self.request(1), proof="none")

    def _started_container_reader(self, queued: Run) -> tuple[Run, FactSource]:
        run = self.submit(
            queued.transition("admitted", reserved=True, resource_id="a" * 64, original_head=None)
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0, start_attempt_id="b" * 32, start_confirmed=True)
        )
        project = self.registry.project_id()
        approval = run.detached_approval
        assert project and run.resource_id
        source = FactSource(
            address=RunAddress(factory_id=project, run_id=run.id),
            resource_id=run.resource_id,
            start_attempt_id=run.start_attempt_id,
            generation=approval.runtime_sha256 if approval else None,
        )
        return run, source

    def _check_rotated_reader_backlog(
        self, queued: Run, *, proof: Literal["complete", "none", "id_only"] = "complete"
    ) -> None:
        run, source = self._started_container_reader(queued)
        approval = run.detached_approval
        assert run.resource_id
        resource: Resource
        if run.target is not None:
            assert run.image
            resource = SandboxResource(run.resource_id, run.id, run.image)
        else:
            resource = Container(run.id, run.resource_id, "image", True, "running", None, False)
        environment = MagicMock(spec=Environment, run=run)
        environment.fact_source.return_value = source
        allow_record, recorded = Event(), Event()
        execution = None if proof == "none" else "c" * 64
        command = "d" * 64 if proof == "complete" and isinstance(resource, Container) else None

        class Reader:
            sent = False

            async def receive(self) -> ObservationFrame | None:
                if approval is None and not self.sent:
                    self.sent = True
                    view = ObservationView(
                        run_id=run.id,
                        process="alive",
                        journal="fixture",
                        journal_status=JournalStatus(
                            revision=1, status="active", nodes={}, answers={}
                        ),
                    )
                    return ViewFrame(
                        kind="view", seq=1, payload=View(control=view, artifact_head=1)
                    )
                await asyncio.Event().wait()
                return None

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            if not await asyncio.to_thread(allow_record.wait, 2):
                raise OSError("test did not allow the execution callback")
            if execution is not None:
                await record_execution(execution, docker_command_sha256=command)
            recorded.set()
            yield Reader()

        host = Host(self.root, open_observation=opener)
        state = _LiveRun(_binding_key(run), artifact_head=1, reconcile_at=2, verified_until=2)
        windows: list[ArtifactRange] = []

        async def collect(
            _environment: Environment,
            _resource: Resource,
            session: Session,
            before: registry_module.ArtifactCheckpoint,
            window: ArtifactRange,
            completed: Future[tuple[int, bool]],
        ) -> None:
            windows.append(window)
            completed.set_result(await self._commit_attachment(host, session, before, window))

        with (
            ObservationSessions(opener, self.registry) as sessions,
            patch.object(host, "_collect_live_file", side_effect=collect),
            patch.object(
                self.registry,
                "authorize_observer_transfer",
                wraps=self.registry.authorize_observer_transfer,
            ) as authorize,
        ):
            commands = MagicMock()
            commands.occupied.return_value = True
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), commands)

            def receive() -> None:
                host._receive_live(live, state, run, environment, resource, 1)

            receive()
            session = state.session
            assert session is not None
            try:
                receive()
                pending = self.registry.get(run.id).observer_pending
                assert pending is not None
                self.assertTrue(pending.no_transfer_authorized)
                self.assertIsNone(pending.execution_id)
                self.assertIsNone(state.file_result)
            finally:
                allow_record.set()
            self.assertTrue(recorded.wait(1))
            bound = self.registry.get(run.id).observer_pending
            assert bound is not None
            self.assertEqual(bound.execution_id, execution)
            self.assertEqual(bound.docker_command_sha256, command)
            self.assertTrue(bound.no_transfer_authorized)
            if proof == "id_only":
                receive()
                authorize.assert_not_called()
                self.assertIsNone(state.file_result)
                self.assertEqual(self.registry.get(run.id).observer_pending, bound)
                return
            if approval is None:
                self._await_host(lambda: state.artifact_head == 1, receive)
            for head in (1, 2):
                if head == 2:
                    state.artifact_head = head
                receive()
                self._await_host(lambda: not session.file_running, lambda: None)
                receive()
                self.assertEqual(state.artifact_next, head)
                self.assertIsNone(state.file_result)
            authorize.assert_called_once_with(bound)
            self.assertEqual(windows, [ArtifactRange(0, 1), ArtifactRange(1, 2)])
            self.assertFalse(session.reservation.no_transfer_authorized)
        self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_live_frame_commit_precedes_new_file_admission_without_an_idle_turn(self) -> None:
        run, resource, source = self._started_sandbox(1)
        environment = MagicMock(spec=Environment, run=run)
        environment.fact_source.return_value = source
        permit, _ = self.registry.reserve_observer(source)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = Session(permit, self.registry, loop, lambda: 1.0, notify_frame=Event().set)
        state = _LiveRun(_binding_key(run), session=session, artifact_head=1)
        host = Host(self.root)
        admissions: list[tuple[int, str | None]] = []

        def busy(*_args: object) -> bool:
            checkpoint = self.registry.fact_checkpoint(source)
            admissions.append((checkpoint.next_fact, self.registry.get(run.id).journal))
            return False  # A full slot leaves backlog for the very next frame.

        sessions, commands = MagicMock(), MagicMock()
        sessions.start_file.side_effect = busy
        commands.occupied.return_value = False
        live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), commands)

        def receive(frame: PageFrame | ViewFrame) -> None:
            session._pending = PendingFrame(frame, 1.0)
            host._receive_live(live, state, run, environment, resource, 1.0)

        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        page = FactPage(start=0, head=1, facts=(fact,))
        receive(PageFrame(kind="page", seq=1, payload=page))
        control = ObservationView(run_id=run.id, process="alive", journal="fixture")
        with patch.object(host, "reconcile_view"):
            receive(ViewFrame(kind="view", seq=2, payload=View(control=control, artifact_head=1)))
            with (
                patch.object(host, "apply_view", side_effect=StaleCheckpoint("store was busy")),
                self.assertRaises(StaleCheckpoint),
            ):
                receive(
                    ViewFrame(kind="view", seq=3, payload=View(control=control, artifact_head=2))
                )
        self.assertEqual(admissions, [(1, None), (1, "fixture")])
        self.assertEqual(state.artifact_head, 1)

    def test_reader_end_blocks_new_files_but_still_requires_transport_proof(self) -> None:
        run, resource, source = self._started_sandbox(1)
        waiting, release = Event(), Event()

        class Reader:
            sent = False

            async def receive(self) -> ObservationFrame | None:
                if not self.sent:
                    self.sent = True
                    return EndFrame(kind="end", seq=2, payload=End(reason="lease", sent_until=0))
                waiting.set()
                if not await asyncio.to_thread(release.wait, 2):
                    raise AssertionError("test did not release the transport")
                raise ObservationError("invalid")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            await record_execution("active-observer")
            yield Reader()

        async def transfer() -> None:
            raise AssertionError("a file was dispatched after End")

        with ObservationSessions(opener, self.registry) as sessions:
            session = sessions.open(resource, source)
            assert session is not None
            try:
                self.assertTrue(waiting.wait(1))
                self.assertFalse(sessions.start_file(session, transfer))
                self.assertTrue(session.reservation.no_transfer_authorized)
                self.assertEqual(self.registry.get(run.id).observer_pending, session.reservation)
                self.assertFalse(session.reader_done())
                self.assertEqual(session.delivery_outcome(), "neutral")
            finally:
                release.set()
            self._await_host(session.reader_done, lambda: None)
            self.assertEqual(session.delivery_outcome(), "invalid")

    def test_sandbox_session_commits_file_authority_and_tracks_execution_in_either_order(
        self,
    ) -> None:
        for number, execution_first in enumerate((True, False), 1):
            with self.subTest(execution_first=execution_first):
                run, resource, source = self._started_sandbox(number)
                recorded, dispatched, allow_record = Event(), Event(), Event()

                class WaitingReader:
                    async def receive(self) -> ObservationFrame | None:
                        await asyncio.Event().wait()
                        return None

                @asynccontextmanager
                async def open_reader(
                    _resource: Resource,
                    _request: ObservationRequest,
                    *,
                    record_execution: RecordExecution,
                    gate: Event = allow_record,
                    done: Event = recorded,
                ) -> AsyncIterator[WaitingReader]:
                    if not await asyncio.to_thread(gate.wait, 2):
                        raise OSError("test did not allow the execution callback")
                    await record_execution("active-observer")
                    done.set()
                    yield WaitingReader()

                async def transfer(
                    resource: SandboxResource = resource, done: Event = dispatched
                ) -> None:
                    pending = Registry(self.root).get(resource.run_id).observer_pending
                    assert pending is not None
                    self.assertFalse(pending.no_transfer_authorized)
                    done.set()

                with ObservationSessions(open_reader, self.registry) as sessions:
                    try:
                        session = sessions.open(resource, source)
                        assert session is not None
                        if execution_first:
                            allow_record.set()
                            self.assertTrue(recorded.wait(1))
                        self.assertTrue(session.reservation.no_transfer_authorized)
                        with (
                            patch.object(
                                self.registry, "authorize_observer_transfer", side_effect=OSError()
                            ),
                            self.assertRaises(OSError),
                        ):
                            sessions.start_file(session, transfer)
                        self.assertFalse(dispatched.is_set())
                        self.assertTrue(session.reservation.no_transfer_authorized)
                        self.assertTrue(sessions.start_file(session, transfer))
                        self.assertTrue(dispatched.wait(1))
                        allow_record.set()
                        self.assertTrue(recorded.wait(1))
                        self._await_host(session.file_result, lambda: None)
                        pending = Registry(self.root).get(run.id).observer_pending
                        assert pending is not None
                        self.assertEqual(session.reservation, pending)
                        self.assertEqual(pending.execution_id, "active-observer")
                        self.assertFalse(pending.no_transfer_authorized)
                    finally:
                        allow_record.set()
                self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_control_receive_allows_verified_open_and_keeps_each_transport_deadline(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        open_limit = observation_transport.OPEN_SECONDS
        first_limit = observation_transport.FIRST_FRAME_SECONDS

        def check_phase(
            before_start: float, after_start: float, expected_started: bool, expected_outcome: str
        ) -> None:
            started = Event()
            view_sent = Event()

            @asynccontextmanager
            async def open_reader(
                resource: Resource,
                request: ObservationRequest,
                *,
                record_execution: RecordExecution,
            ) -> AsyncIterator[ObservationReader]:
                self.assertEqual(resource, workspace)

                async def execute(output: observation_transport.ObservationSession) -> int:
                    await asyncio.sleep(before_start)
                    output.started()
                    started.set()
                    await asyncio.sleep(after_start)
                    ready = ReadyFrame(
                        kind="ready",
                        seq=0,
                        payload=Ready(
                            source=source,
                            requested_start=request.next_fact,
                            protocol="factory-observation/1",
                        ),
                    )
                    view = ViewFrame(
                        kind="view",
                        seq=1,
                        payload=View(
                            control=ObservationView(run_id=run.id, process="unstarted"),
                            artifact_head=0,
                        ),
                    )
                    end = EndFrame(
                        kind="end",
                        seq=2,
                        payload=End(reason="lease", sent_until=request.next_fact),
                    )
                    await output.stdout(encode_observation_frame(ready))
                    await output.stdout(encode_observation_frame(view))
                    view_sent.set()
                    await output.stdout(encode_observation_frame(end))
                    return 0

                async with observation_transport.observation_session(request, execute) as reader:
                    yield reader

            with ObservationSessions(open_reader, self.registry) as sessions:
                session = sessions.open(workspace, source)
                assert session is not None
                (read,) = session.futures()
                if expected_outcome == "eof":
                    self.assertTrue(view_sent.wait(open_limit + 1))
                    self._await_host(lambda: session.take() is not None, lambda: None)
                    self.assertIsNone(read.result(timeout=open_limit + first_limit + 2))
                else:
                    with self.assertRaisesRegex(ObservationError, "observation-interrupted"):
                        read.result(timeout=open_limit + first_limit + 2)
                self.assertEqual(started.is_set(), expected_started)
                self.assertEqual(session.delivery_outcome(), expected_outcome)
                self.assertEqual(self.registry.get(run.id).observer_pending, session.reservation)
                self.assertTrue(sessions.close(run.id))
                self.assertIsNone(self.registry.get(run.id).observer_pending)

        for phase, before_start, after_start, expected_started, expected_outcome in (
            ("valid_open", first_limit + 0.2, 0.0, True, "eof"),
            ("expired_open", open_limit + 0.2, 0.0, False, "interrupted"),
            ("expired_ready", 0.0, first_limit + 0.2, True, "interrupted"),
        ):
            with self.subTest(phase=phase):
                check_phase(before_start, after_start, expected_started, expected_outcome)

    def test_coalesced_and_lost_wakes_preserve_both_fact_pages(self) -> None:
        fixtures = [self._started_worktree(number) for number in (2, 4)]
        sources = [env.fact_source(path) for _, env, path in fixtures]
        release = asyncio.Event()

        class Reader:
            def __init__(self, run_id: str) -> None:
                self.run_id = run_id
                self.position = 0

            async def receive(self) -> ObservationFrame | None:
                await release.wait()
                if self.position == 2:
                    await asyncio.Event().wait()
                start = self.position
                fact = LedgerFact(
                    source_id=ledger_source_id(self.run_id, start),
                    kind="reserved",
                    data={"at": start},
                )
                self.position += 1
                return PageFrame(
                    seq=self.position,
                    kind="page",
                    payload=FactPage(start=start, head=2, facts=(fact,)),
                )

        @asynccontextmanager
        async def opener(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader(request.source.address.run_id)

        class Complete(Exception):
            pass

        host = Host(self.root)
        with (
            ThreadPoolExecutor() as pool,
            patch.object(host, "_service_admission"),
            ObservationSessions(opener, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 2) as checks,
            WorkSlots[str, None]("test-metrics", 2) as metrics,
            WorkSlots[str, None]("test-worker", 2) as workers,
            WorkSlots[str, None]("test-command", 2) as commands,
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)
            notified = Semaphore(0)
            signal = sessions._ready.set
            wait = sessions._ready.wait
            expected_fact = 0

            def notify() -> None:
                if expected_fact == 0:
                    signal()
                notified.release()

            def wait_for_signal(timeout: float) -> bool:
                nonlocal expected_fact
                self.assertFalse(sessions._ready.is_set())
                reopened = Registry(self.root)
                for source in sources:
                    self.assertEqual(reopened.fact_checkpoint(source).next_fact, expected_fact)
                if expected_fact == 2:
                    raise Complete
                if expected_fact == 0:
                    self.assertGreater(timeout, 0)
                    # Release both producers only once the Host is waiting.
                    sessions._loop.call_soon_threadsafe(release.set)
                    self.assertTrue(wait(2))
                for _ in sources:
                    self.assertTrue(notified.acquire(timeout=2))
                # On the second turn both hints are lost. Only the timeout remains.
                expected_fact += 1
                return wait(timeout)

            self.enterContext(patch.object(sessions._ready, "set", new=notify))
            self.enterContext(patch.object(sessions._ready, "wait", new=wait_for_signal))
            for (run, env, path), source in zip(fixtures, sources, strict=True):
                live.runs[run.id] = _LiveRun(
                    _binding_key(run),
                    session=sessions.open(path, source),
                    route=(env, path),
                    verified_until=float("inf"),
                    reconcile_at=float("inf"),
                )
            # Bound the test even if _serve bypasses the wait or starts spinning.
            runs = self.registry.list(open_only=True)
            with (
                patch.object(
                    host.registry,
                    "poll",
                    side_effect=[(runs, ())] * 3 + [AssertionError("Host skipped the frame wait")],
                ),
                self.assertRaises(Complete),
            ):
                host._serve(pool, pool, {}, {}, live=live)

    def test_frame_wakes_keep_the_background_poll_deadline(self) -> None:
        host = Host(self.root)
        run = self.submit(self.request(2).transition("admitted", reserved=True))
        waiting = self.submit(self.request(4))
        live = MagicMock(spec=_LiveWork)
        live.sessions = MagicMock(spec=ObservationSessions)
        executor = MagicMock(spec=ThreadPoolExecutor)
        finished: Future[None] = Future()
        finished.set_result(None)
        executor.submit.return_value = finished

        class Complete(Exception):
            pass

        with (
            patch("factory.isolated_runs.host.time") as clock,
            patch.object(registry_module, "_read_run", wraps=registry_module._read_run) as decoded,
            patch.object(registry_module, "_pending_publication", return_value=[]) as pending,
            patch.object(host, "_service_live") as service,
        ):
            clock.monotonic.return_value = 0.0
            # The first pass ends at 10 ms. The second frame crosses the 60 ms poll deadline.
            finishes = iter((0.01, 0.03, 0.07, 0.08))
            wakes = iter((0.02, 0.04, 0.07))
            waits: list[tuple[float, int, int]] = []

            def service_frames(
                _live: _LiveWork, runs: list[Run], neighbors: int, _now: float
            ) -> set[str]:
                self.assertEqual(live.poll_due, len(waits) in (0, 3))
                expected = [run.id, waiting.id] if live.poll_due else [run.id]
                self.assertEqual([row.id for row in runs], expected)
                self.assertEqual(decoded.call_count, len(expected))
                self.assertEqual(neighbors, 0)
                if len(waits) == 1:
                    self.registry.stop(run.id, "stop between frames")
                if len(waits) >= 2:
                    self.assertEqual(runs[0].stop_reason, "stop between frames")
                decoded.reset_mock()
                clock.monotonic.return_value = next(finishes)
                return set()

            def wait(timeout: float) -> None:
                waits.append((round(timeout, 3), pending.call_count, executor.submit.call_count))
                if (now := next(wakes, None)) is None:
                    raise Complete
                clock.monotonic.return_value = now

            service.side_effect = service_frames
            live.sessions.wait_for_frame.side_effect = wait
            with self.assertRaises(Complete):
                host._serve(MagicMock(), executor, {}, {}, live=live)
            self.assertEqual(waits, [(0.05, 1, 1), (0.03, 1, 1), (0, 1, 1), (0.05, 2, 2)])

    def test_host_restart_uses_committed_position_and_rejects_an_old_session(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        starts: list[int] = []
        old_sessions: list[Session] = []
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        page = FactPage(start=0, head=1, facts=(fact,))

        class Reader:
            def __init__(self, start: int) -> None:
                self.sent = start == 1

            async def receive(self) -> ObservationFrame | None:
                if not self.sent:
                    self.sent = True
                    return PageFrame(kind="page", seq=1, payload=page)
                await asyncio.Event().wait()
                raise AssertionError("held observer must be cancelled")

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            starts.append(request.next_fact)
            yield Reader(request.next_fact)

        for cut in ("before", "after", "reopen"):
            host = Host(self.root, open_observation=open_reader)
            with (
                ObservationSessions(open_reader, self.registry) as sessions,
                WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
                WorkSlots[str, None]("test-metrics", 1) as metrics,
                WorkSlots[str, None]("test-worker", 1) as workers,
                WorkSlots[str, None]("test-command", 1) as commands,
                patch.object(host, "_verify_live_resource", return_value=(environment, workspace)),
            ):
                live = _LiveWork(sessions, checks, metrics, workers, commands)

                def turn(host: Host = host, live: _LiveWork = live) -> set[str]:
                    return host._service_live(
                        live, self.registry.list(open_only=True), 0, time.monotonic()
                    )

                def reader_held(live: _LiveWork = live) -> bool:
                    return run.id in live.runs and live.runs[run.id].held

                def session_open(live: _LiveWork = live) -> bool:
                    return run.id in live.runs and live.runs[run.id].session is not None

                if cut == "before":
                    with patch(
                        "factory.database.sqlite.isolated_run_registry._advance_fact",
                        side_effect=OSError("before commit"),
                    ):
                        self._await_host(reader_held, turn)
                    self.assertEqual(Registry(self.root).fact_checkpoint(source).next_fact, 0)
                    continue
                self._await_host(
                    session_open,
                    turn,
                )
                session = live.runs[run.id].session
                assert session is not None
                if cut == "after":
                    self._await_host(
                        lambda: Registry(self.root).fact_checkpoint(source).next_fact == 1, turn
                    )
                    old_sessions.append(session)
                else:
                    self._await_host(lambda: len(starts) == 3, turn)
                    with self.assertRaises(StaleCheckpoint), old_sessions[0].guard():
                        self.fail("same-attempt callback regained authority")
                    repository = Observations(Registry(self.root))
                    context = CallContext(
                        factory_id=source.address.factory_id, actions=frozenset({"read"})
                    )
                    watchers = [repository.watch(context, source.address) for _ in range(3)]
                    try:
                        for watcher in watchers:
                            self.assertEqual(next(watcher).address, source.address)
                        for _ in range(4):
                            turn()
                    finally:
                        for watcher in watchers:
                            watcher.close()
        self.assertEqual(starts, [0, 0, 1])
        rows = saved_facts(Registry(self.root), run.id)
        self.assertEqual(
            [item.model_dump() for _, item in rows if item.source_id == fact.source_id],
            [fact.model_dump()],
        )

    def test_observer_reservation_survives_unknown_launch_and_reaped_before_clear(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        before = saved_facts(self.registry, run.id)
        original, position = self.registry.reserve_observer(source)
        self.assertEqual(position, 0)
        restarted = Registry(self.root)
        self.assertNotIn("observer_pending", restarted.get(run.id).public(detail=True))
        with self.assertRaises(StaleCheckpoint):
            restarted.reserve_observer(source)
        self.assertEqual(saved_facts(restarted, run.id), before)
        # The fixture proves this original launch never reached transport.
        restarted.clear_observer(original)
        launches = Event()

        class UnacknowledgedReader:
            async def receive(self) -> ObservationFrame | None:
                launches.set()
                raise ObservationRetirementUnknown()

        @asynccontextmanager
        async def unacknowledged(
            _resource: Resource,
            _request: ObservationRequest,
            *,
            record_execution: RecordExecution,
        ) -> AsyncIterator[ObservationReader]:
            yield UnacknowledgedReader()

        with self.assertRaises(ObservationRetirementUnknown):
            with ObservationSessions(unacknowledged, restarted) as sessions:
                active = sessions.open(workspace, source)
                assert active is not None
                self.assertTrue(launches.wait(0.5))
                self._await_host(active.reader_done, lambda: None)
        pending = restarted.get(run.id).observer_pending
        assert pending is not None
        self.assertIsNone(pending.execution_id)
        with self.assertRaises(StaleCheckpoint):
            restarted.clear_observer(original)
        with self.assertRaises(StaleCheckpoint):
            restarted.reserve_observer(source)
        # Simulate separate exact retirement evidence for the unacknowledged execution.
        restarted.clear_observer(pending)

        class EndedReader:
            async def receive(self) -> ObservationFrame | None:
                return None

        @asynccontextmanager
        async def reaped(
            _resource: Resource,
            _request: ObservationRequest,
            *,
            record_execution: RecordExecution,
        ) -> AsyncIterator[EndedReader]:
            await record_execution("verified-command-fixture")
            yield EndedReader()

        with ObservationSessions(reaped, restarted) as sessions:
            active = sessions.open(workspace, source)
            assert active is not None
            self._await_host(active.reader_done, lambda: None)
            checkpoint = restarted.get(run.id).observer_pending
            assert checkpoint is not None
            self.assertEqual(checkpoint.execution_id, "verified-command-fixture")
            with (
                patch.object(restarted, "clear_observer", side_effect=OSError("before clear")),
                self.assertRaisesRegex(OSError, "before clear"),
            ):
                sessions.close(run.id)
            self.assertEqual(Registry(self.root).get(run.id).observer_pending, checkpoint)
            wrong = checkpoint.model_copy(update={"execution_id": "old-command-fixture"})
            with self.assertRaises(StaleCheckpoint):
                Registry(self.root).clear_observer(wrong)
            reconciler = Registry(self.root)
            reconciler.clear_observer(checkpoint)
            replacement, _ = reconciler.reserve_observer(source)
            self.assertTrue(sessions.close(run.id))
            self.assertEqual(reconciler.get(run.id).observer_pending, replacement)
            reconciler.clear_observer(replacement)
        self.assertIsNone(Registry(self.root).get(run.id).observer_pending)
        self.assertEqual(saved_facts(Registry(self.root), run.id), before)

    def test_unknown_retirement_preserves_check_cadence_warning_and_stop(self) -> None:
        run, resource, source = self._started_sandbox(1)
        assert run.start_attempt_id
        receipt = StartReceipt(
            run_id=run.id, resource_id=resource.id, start_attempt_id=run.start_attempt_id
        )
        environment = MagicMock(spec=Environment, managed=False)
        environment.observe.return_value = Observation(
            run_id=run.id, process="alive", start_receipt=receipt
        )
        environment.call.return_value = ObservationView(
            run_id=run.id, process="alive", start_receipt=receipt, stop_applied=True
        ).model_dump_json()

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationRetirementUnknown()

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            await record_execution("fixture-observer")
            yield Reader()

        host = Host(self.root)
        with (
            ExitStack() as stack,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(host, "_verify_live_resource", return_value=(environment, resource)),
            patch.object(host.registry, "apply", wraps=host.registry.apply) as apply,
        ):
            sessions = stack.enter_context(ObservationSessions(opener, self.registry))
            session = sessions.open(resource, source)
            assert session is not None
            self._await_host(session.reader_done, lambda: None)
            state = _LiveRun(_binding_key(run), session=session)
            idle = MagicMock()
            idle.take.return_value = None
            live = _LiveWork(sessions, checks, idle, idle, commands, {run.id: state})
            warning = "Answer delivery is still unproved"
            self.registry.change(
                run.id, lambda r: r.model_copy(update={"reason": warning, "wait_reason": "owner"})
            )
            probes = []
            for tick in range(100):
                if tick == 25:
                    self.assertEqual(self.registry.get(run.id).reason, warning)
                    self.registry.change(
                        run.id, lambda r: r.model_copy(update={"reason": None, "wait_reason": None})
                    )
                host._service_live(live, [self.registry.get(run.id)], 0, 100 + tick / 20)
                if job := checks._jobs.get(run.id):
                    job.result(timeout=1)
                    probes.append(tick)
            current = self.registry.get(run.id)
            self.assertEqual(current.wait_reason, "manual")
            self.assertEqual(current.reason, "Previous observation execution retirement is unknown")
            self.assertIs(state.session, session)
            self.assertTrue(state.retirement_pending)
            self.assertEqual((len(probes), apply.call_count), (3, 1))
            self.assertEqual(probes, [0, 40, 80])
            self.assertLess(state.verified_until, 105)
            stopped = self.registry.stop(run.id, "fixture stop")
            host._service_live(live, [stopped], 0, 105)
            commands._jobs[run.id].result(timeout=1)
            self.assertEqual(environment.call.call_args.args, (resource, "stop", "fixture stop"))
            current = self.registry.get(run.id)
            self.assertTrue(current.stop_applied)
            self.assertEqual(current.observer_pending, session.reservation)
            with self.assertRaises(ObservationRetirementUnknown):
                stack.close()

    def test_resource_probe_retry_waits_for_due_time_without_a_reader(self) -> None:
        run, resource, source = self._started_sandbox(1)
        environment = MagicMock(spec=Environment)
        environment.fact_source.return_value = source
        host = Host(self.root)
        with (
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            patch.object(
                host,
                "_verify_live_resource",
                side_effect=[StaleCheckpoint("stale"), (environment, resource)],
            ) as verify,
        ):
            idle = MagicMock()
            idle.take.return_value = None
            sessions = MagicMock()
            live = _LiveWork(sessions, checks, idle, idle, idle)
            state = _LiveRun(_binding_key(run))
            host._observation_turn(live, state, run, 0, 100)
            with self.assertRaises(StaleCheckpoint):
                checks._jobs[run.id].result(timeout=1)
            host._observation_turn(live, state, run, 0, 100.05)
            host._observation_turn(live, state, run, 0, 101.95)
            self.assertFalse(checks.occupied(run.id))
            sessions.open.assert_not_called()
            host._observation_turn(live, state, run, 0, 102)
            checks._jobs[run.id].result(timeout=1)
            host._observation_turn(live, state, run, 0, 102.05)
            self.assertEqual(verify.call_count, 2)
            sessions.open.assert_called_once_with(resource, source)

    def test_host_resource_checks_and_docker_metrics_have_independent_deadlines(self) -> None:
        resource_id = "a" * 64
        run = self.submit(
            self.request(1)
            .transition("admitted", reserved=True, resource_id=resource_id)
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0)
        )
        environment = Environment(self.root, run)
        container = Container(run.id, resource_id, "image", True, "running", None, False)
        opened = Event()

        class IdleReader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("idle reader must be cancelled")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[IdleReader]:
            opened.set()
            yield IdleReader()

        host = Host(self.root, open_observation=opener)
        now = 100.0
        with (
            ObservationSessions(opener, self.registry, clock=lambda: now) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(
                host, "_verify_live_resource", return_value=(environment, container)
            ) as verify,
            patch.object(host, "sample_live") as sample,
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(live, self.registry.list(open_only=True), 0, now)

            self._await_host(lambda: opened.is_set() and sample.call_count == 1, turn)
            turn()
            now = 101.0
            turn()
            self.assertEqual((verify.call_count, sample.call_count), (1, 1))
            now = 102.0
            self._await_host(lambda: verify.call_count == 2, turn)
            self.assertEqual(sample.call_count, 1)
            turn()
            now = 104.0
            self._await_host(lambda: verify.call_count == 3, turn)
            turn()
            now = 105.0
            self._await_host(lambda: sample.call_count == 2, turn)
            self.assertEqual(verify.call_count, 3)
            self.assertIsNotNone(live.runs[run.id].session)

    def _shared(self, number: int, *, predecessor: str | None = None) -> Run:
        graph: LockedGraph = {
            "nodes": [],
            "tasks": {},
            "agents": {},
            "sources": {},
            "after_archive": "teacher",
        }
        proposal = "a" * 64
        intake = FrozenIntake(
            proposal_id=proposal,
            graph=graph,
            graph_sha256=graph_identity(graph),
            policy_sha256="b" * 64,
            source_files={},
        )

        run = self.request(number, predecessor=predecessor)
        return self.submit(
            run.model_copy(
                update={
                    "mode": "shared",
                    "intake": intake,
                    "request": run.request.model_copy(update={"task": proposal}),
                }
            )
        )

    def test_busy_shared_checkout_does_not_bind_unverified_predecessor(self) -> None:
        owner = self._shared(2)
        self.registry.admit(lambda _: 3)
        parent = self.submit(self.request(3))
        completed = self.registry.change(
            parent.id,
            lambda run: run.model_copy(
                update={
                    "finished_at": 4.0,
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                }
            ),
        )
        receipt = bind_fixture_receipt(self.root, completed)
        child = self._shared(4, predecessor=parent.id)
        checked: list[str] = []

        def verify(candidate: Run) -> None:
            checked.append(candidate.id)

        with patch.object(registry_module, "verify_accepted_ref") as ref:
            for _ in range(2):
                self.registry.admit(lambda _: 3, verify_predecessor=verify)
                pending = self.registry.get(child.id)
                self.assertEqual(pending.wait_reason, "project_slot")
                self.assertEqual(len(pending.waits), 1)
                self.assertIsNone(pending.base)
                self.assertIsNone(pending.predecessor_result_id)
            ref.assert_not_called()
            self.assertFalse(checked)
            self.registry.change(
                owner.id,
                lambda run: run.model_copy(
                    update={
                        "reserved": False,
                        "finished_at": 5.0,
                        "result": Result(outcome="cancelled", reason="owner stopped"),
                    }
                ),
            )
            ref.side_effect = Invalid("Missing accepted ref")
            self.registry.admit(lambda _: 3, verify_predecessor=verify)
            pending = self.registry.get(child.id)
            self.assertIn("Missing accepted ref", pending.reason or "")
            self.assertIsNone(pending.base)
            self.assertIsNone(pending.predecessor_result_id)
            ref.side_effect = None
            self.registry.admit(lambda _: 3, verify_predecessor=verify)
            admitted = self.registry.get(child.id)
            self.assertTrue(admitted.reserved)
            self.assertEqual(admitted.predecessor_result_id, receipt.result_id)
            self.assertEqual(checked, [child.id, child.id])
            self.assertEqual(ref.call_count, 2)

    def test_readiness_can_write_elsewhere_and_skips_an_occupied_shared_checkout(self) -> None:
        owner = self._shared(2)
        self.registry.admit(lambda _: 3)
        self.assertTrue(self.registry.get(owner.id).reserved)
        waiting = self._shared(4)
        worktree = self.submit(self.request(6))
        qualified: list[str] = []

        def readiness(run: Run) -> int:
            qualified.append(run.id)
            # This independent writer would time out if readiness still held the admission write.
            Registry(self.root).publish_fact(
                run.id, RunUpdate(source_id="fixture:ready", kind="fixture", data={})
            )
            return 3

        self.registry.admit(readiness)
        self.assertEqual(qualified, [worktree.id])
        self.assertEqual(self.registry.get(waiting.id).wait_reason, "project_slot")
        self.assertTrue(self.registry.get(worktree.id).reserved)

    def test_reaped_observer_releases_only_old_binding_and_services_current_stop(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        opened, stopped = Event(), Event()

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("old reader must retire")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            await record_execution("old-command")
            opened.set()
            yield Reader()

        new_attempt = "c" * 32

        def verify(current: Run) -> tuple[Environment, Path]:
            return Environment(self.root, current), workspace

        def call(
            current: Environment,
            _resource: Resource,
            action: str,
            *details: str,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            self.assertEqual(current.run.start_attempt_id, new_attempt)
            if checkpoint is not None:
                checkpoint()
            if action == "stop":
                response = stop_receiver(current.directory, details[0])
                stopped.set()
                return response.model_dump_json()
            self.assertEqual(action, "observe")
            return read_observation(current.directory).model_dump_json()

        host = Host(self.root, open_observation=opener)
        with (
            ObservationSessions(opener, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(host, "_verify_live_resource", side_effect=verify),
            patch.object(Environment, "call", autospec=True, side_effect=call),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(
                    live, self.registry.list(open_only=True), 0, time.monotonic()
                )

            self._await_host(opened.is_set, turn)
            old = self.registry.get(run.id).observer_pending
            assert old is not None
            self.registry.change(
                run.id, lambda current: current.model_copy(update={"start_attempt_id": new_attempt})
            )
            atomic_json(
                environment.directory / "start.json",
                read_binding(environment.directory)
                .model_copy(update={"start_attempt_id": new_attempt})
                .model_dump(mode="json"),
            )
            self.registry.stop(run.id, "current binding only")
            self._await_host(stopped.is_set, turn)
            self._await_host(lambda: self.registry.get(run.id).observer_pending is None, turn)
            self.assertEqual(self.registry.get(run.id).start_attempt_id, new_attempt)
            self.assertTrue((environment.directory / "stop.json").is_file())
            with self.assertRaises(StaleCheckpoint):
                self.registry.clear_observer(old)

    def test_live_view_cannot_write_after_current_durable_permit_is_replaced(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        original, _ = self.registry.reserve_observer(source)
        host = Host(self.root)
        loop = asyncio.new_event_loop()
        session = Session(original, self.registry, loop, time.monotonic, notify_frame=Event().set)
        view = ObservationView(
            run_id=run.id,
            process="alive",
            question=Question(id="old-view-question", text="Old?", opened_at=time.time()),
        )
        checked, resume = Event(), Event()
        checkpoint = host.checkpoint

        def pause(current: Run) -> None:
            checkpoint(current)
            if not checked.is_set():
                checked.set()
                if not resume.wait(1.5):
                    raise AssertionError("fixture must resume view")

        try:
            with (
                ThreadPoolExecutor(1) as executor,
                patch.object(host, "checkpoint", side_effect=pause),
            ):
                effect = executor.submit(
                    host._apply_live_view,
                    run.id,
                    environment,
                    workspace,
                    session,
                    time.monotonic(),
                    view,
                )
                try:
                    self.assertTrue(checked.wait(1))
                    self.registry.clear_observer(original)
                    replacement, _ = self.registry.reserve_observer(source)
                finally:
                    resume.set()
                with self.assertRaises(StaleCheckpoint):
                    effect.result(1)
            self.assertIsNone(self.registry.get(run.id).question)
            self.assertEqual(self.registry.get(run.id).observer_pending, replacement)
            current = Session(
                replacement, self.registry, loop, time.monotonic, notify_frame=Event().set
            )
            host._apply_live_view(run.id, environment, workspace, current, time.monotonic(), view)
            self.assertEqual(self.registry.get(run.id).question, view.question)
            self.registry.clear_observer(replacement)
        finally:
            loop.close()

    def test_live_page_question_and_stop_advance_during_a_held_worker_grant(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        first = ObservationView(run_id=run.id, process="alive")
        question = PilotQuestionView(
            id="worker-question",
            text="Continue?",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=0,
            delivery="open",
        )
        second = first.model_copy(update={"questions": [question]})
        event = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        frames = (
            ViewFrame(kind="view", seq=1, payload=View(control=first, artifact_head=0)),
            PageFrame(kind="page", seq=2, payload=FactPage(start=0, head=1, facts=(event,))),
            ViewFrame(kind="view", seq=3, payload=View(control=second, artifact_head=0)),
        )
        grant_entered, release, stale, stopped = Event(), Event(), Event(), Event()
        entered_at: list[float] = []

        class Reader:
            index = 0

            async def receive(self) -> ObservationFrame | None:
                if self.index < len(frames):
                    frame = frames[self.index]
                    if self.index == 1:
                        await asyncio.to_thread(grant_entered.wait, 2)
                    self.index += 1
                    return frame
                await asyncio.Event().wait()
                raise AssertionError("observer must be cancelled")

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader()

        host = Host(self.root, open_observation=open_reader)

        def held_grant(current: Run, *_args: object) -> None:
            entered_at.append(time.monotonic())
            grant_entered.set()
            if not release.wait(5):
                raise AssertionError("fixture did not complete the held grant")
            try:
                host.checkpoint(current)
            except StaleCheckpoint:
                stale.set()
                raise

        def command(_resource: Resource, action: str, *_args: str, **_kwargs: object) -> str:
            if action == "observe":
                return first.model_dump_json()
            self.assertEqual(action, "stop")
            stopped.set()
            return first.model_copy(
                update={"process": "exited", "stop_applied": True}
            ).model_dump_json()

        with (
            ObservationSessions(open_reader, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(host, "_verify_live_resource", return_value=(environment, workspace)),
            patch.object(host, "_observe_workers", side_effect=held_grant),
            patch.object(environment, "call", side_effect=command),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(
                    live, self.registry.list(open_only=True), 0, time.monotonic()
                )

            try:
                self._await_host(lambda: self.registry.get(run.id).questions == (question,), turn)
                self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 1)
                self.assertTrue(workers.occupied(run.id))
                self._await_host(lambda: time.monotonic() - entered_at[0] > 1.5, turn)
                self.registry.stop(run.id, "Owner stopped before the grant returned")
                self._await_host(stopped.is_set, turn)
                self.assertTrue(workers.occupied(run.id))
            finally:
                release.set()
            self.assertTrue(stale.wait(1), "a stale grant response kept write authority")

    @staticmethod
    def _hold_view_commit(reader: Connection) -> Callable[[Connection, Run], None]:
        def store(db: Connection, current: Run) -> None:
            _store(db, current)
            # Take a real shared lock after UPDATE, not during the earlier checkpoint.
            reader.execute("BEGIN")
            reader.execute("SELECT record FROM isolated_runs").fetchone()

        return store

    def test_busy_view_commit_keeps_reader_and_applies_next_page_once(self) -> None:
        run, resource, source = self._started_sandbox(1)
        environment = MagicMock(spec=Environment, run=run, managed=True)
        environment.fact_source.return_value = source
        permit, _ = self.registry.reserve_observer(source)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = Session(permit, self.registry, loop, lambda: 1.0, notify_frame=Event().set)
        state = _LiveRun(
            _binding_key(run),
            session=session,
            route=(environment, resource),
            verified_until=2,
            reconcile_at=2,
        )
        idle = MagicMock()
        idle.take.return_value = None
        idle.occupied.return_value = False
        sessions = MagicMock()
        live = _LiveWork(sessions, idle, idle, idle, idle)
        host = Host(self.root)
        assert source.start_attempt_id is not None
        control = ObservationView(
            run_id=run.id,
            process="alive",
            journal="fixture",
            worker_scope=WorkerScope(
                address=source.address,
                resource_id=resource.id,
                start_attempt_id=source.start_attempt_id,
            ),
            worker_requests=[Lease(run_id=run.id, dispatch="a" * 32, pool="native")],
        )
        view = ViewFrame(seq=1, kind="view", payload=View(control=control, artifact_head=0))
        session._pending = PendingFrame(view, 1.0)
        with (
            database(self.root, control=True) as reader,
            patch.object(registry_module, "time", wraps=time) as clock,
            patch.object(registry_module, "_store", wraps=self._hold_view_commit(reader)) as store,
        ):
            clock.monotonic.return_value = 1.0
            clock.sleep.side_effect = lambda _delay: reader.rollback()
            host._observation_turn(live, state, run, 0, 1.0)
            sessions.close.assert_not_called()
            clock.sleep.assert_called_once()
            store.assert_called_once()
        environment.fact_source.assert_called_once_with(resource)
        self.assertEqual(self.registry.get(run.id).journal, "fixture")
        idle.start.assert_called_once()
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        page = PageFrame(seq=2, kind="page", payload=FactPage(start=0, head=1, facts=(fact,)))
        session._pending = PendingFrame(page, 1.0)
        host._observation_turn(live, state, run, 0, 1.0)
        self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 1)
        self.assertEqual(self.registry.get(run.id).observer_pending, permit)
        sessions.close.assert_not_called()

    def test_busy_view_commit_rechecks_deadline_and_session_after_wait(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        permit, _ = self.registry.reserve_observer(environment.fact_source(workspace))
        host = Host(self.root)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        view = ObservationView(run_id=run.id, process="alive", journal="uncommitted")

        def interrupt(cut: str) -> None:
            with (
                database(self.root, control=True) as reader,
                patch.object(registry_module, "time", wraps=time) as clock,
                patch.object(registry_module, "_store", self._hold_view_commit(reader)),
            ):
                stamp = 1.0
                session = Session(
                    permit, self.registry, loop, lambda: stamp, notify_frame=Event().set
                )
                clock.monotonic.return_value = stamp

                def release(_delay: float) -> None:
                    nonlocal stamp
                    reader.rollback()
                    if cut == "budget":
                        clock.monotonic.return_value += 0.05
                    elif cut == "view":
                        stamp += 1.5
                    else:
                        session._close_effects(clean=False)

                clock.sleep.side_effect = release
                with self.assertRaises(StaleCheckpoint):
                    host._apply_live_view(run.id, environment, workspace, session, stamp, view)
                clock.sleep.assert_called_once()
                self.assertIsNone(self.registry.get(run.id).journal)

        for cut in ("budget", "view", "session"):
            with self.subTest(cut=cut):
                interrupt(cut)

    def test_runtime_view_expiry_bounds_sqlite_wait_and_rolls_back_before_commit(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        permit, _ = self.registry.reserve_observer(environment.fact_source(workspace))
        host = Host(self.root)
        stamp = 50.0
        clock = [stamp]
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = Session(permit, self.registry, loop, lambda: clock[0], notify_frame=Event().set)
        view = ObservationView(
            run_id=run.id,
            process="alive",
            questions=[
                PilotQuestionView(
                    id="expired",
                    text="Keep going?",
                    purpose="choice",
                    dispatch_id="a" * 32,
                    epoch=0,
                    delivery="open",
                )
            ],
        )

        def apply() -> None:
            host._apply_live_view(run.id, environment, workspace, session, stamp, view)

        with database(self.root, control=True) as writer, ThreadPoolExecutor(1) as executor:
            writer.execute("BEGIN IMMEDIATE")
            before = time.monotonic()
            with self.assertRaisesRegex(StaleCheckpoint, "store was busy"):
                executor.submit(apply).result(timeout=1)
            self.assertLess(time.monotonic() - before, 1)
            clock[0] = stamp + 1.5
        self.assertEqual(Registry(self.root).get(run.id).questions, ())
        clock[0] = stamp

        def expire_after_store(db: Connection, current: Run) -> None:
            _store(db, current)
            if current.questions:
                clock[0] = stamp + 1.5

        with (
            patch("factory.database.sqlite.isolated_run_registry._store", expire_after_store),
            self.assertRaisesRegex(StaleCheckpoint, "expired during Control write"),
        ):
            apply()
        self.assertEqual(Registry(self.root).get(run.id).questions, ())
        clock[0] = stamp

        def keep_reader_through_commit(db: Connection, current: Run) -> None:
            _store(db, current)
            if current.questions:
                db.execute("PRAGMA busy_timeout=1000")
                clock[0] = stamp + 1.49

        with (
            database(self.root, control=True) as reader,
            ThreadPoolExecutor(1) as executor,
            patch(
                "factory.database.sqlite.isolated_run_registry._store",
                keep_reader_through_commit,
            ),
        ):
            reader.execute("BEGIN")
            reader.execute("SELECT record FROM isolated_runs").fetchone()
            with self.assertRaisesRegex(StaleCheckpoint, "store was busy"):
                executor.submit(apply).result(timeout=0.5)
        self.assertEqual(Registry(self.root).get(run.id).questions, ())

    def test_live_command_drains_views_and_allows_facts_before_completion(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        permit, _ = self.registry.reserve_observer(source)
        host = Host(self.root)
        release = Event()
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        page = PageFrame(seq=2, kind="page", payload=FactPage(start=0, head=1, facts=(fact,)))

        def view(seq: int, revision: int) -> ViewFrame:
            return ViewFrame(
                seq=seq,
                kind="view",
                payload=View(
                    control=ObservationView(
                        run_id=run.id,
                        process="alive",
                        journal="fixture journal",
                        journal_status=JournalStatus(
                            revision=revision, status="active", nodes={}, answers={}
                        ),
                    ),
                    artifact_head=1,
                ),
            )

        def hold_command() -> None:
            release.wait()

        async def exercise() -> None:
            loop = asyncio.get_running_loop()
            clock = 50.0
            session = Session(permit, self.registry, loop, lambda: clock, notify_frame=Event().set)
            state = _LiveRun(_binding_key(run), session=session, artifact_next=1)
            frames: asyncio.Queue[tuple[ObservationFrame | None, asyncio.Event]] = asyncio.Queue()

            class Reader:
                async def receive(self) -> ObservationFrame | None:
                    frame, received = await frames.get()
                    received.set()
                    return frame

            async def send(frame: ObservationFrame | None) -> None:
                received = asyncio.Event()
                frames.put_nowait((frame, received))
                await received.wait()

            with (
                WorkSlots[str, None]("test-command", 1) as commands,
                patch.object(host, "reconcile_view") as reconciled,
            ):
                live = _LiveWork(MagicMock(), MagicMock(), MagicMock(), MagicMock(), commands)

                def turn() -> None:
                    host._receive_live(
                        live, state, self.registry.get(run.id), environment, workspace, clock
                    )

                reader = asyncio.create_task(session._pull(Reader()))
                try:
                    self.assertTrue(commands.start(run.id, hold_command))
                    await send(view(1, 1))
                    turn()
                    self.assertTrue(
                        session._pending is None, "The command left a View in the read slot"
                    )
                    self.assertEqual(state.artifact_head, 1)
                    self.assertIsNone(self.registry.get(run.id).journal_status)

                    await send(page)
                    turn()
                    self.assertTrue(commands.occupied(run.id))
                    self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 1)

                    # The host samples its tick before the registry reads and command reap.
                    tick = clock
                    clock += 1
                    await send(view(3, 2))
                    release.set()
                    commands._jobs[run.id].result(timeout=2)
                    clock += 0.01
                    with patch("factory.isolated_runs.host.time", wraps=time) as host_time:
                        host_time.monotonic.return_value = clock
                        host._offer_command(live, state, self.registry.get(run.id), tick, {})
                    turn()
                    self.assertFalse(commands.occupied(run.id))
                    self.assertIsNone(self.registry.get(run.id).journal_status)
                    reconciled.assert_not_called()

                    clock += 0.01
                    await send(view(4, 3))
                    turn()
                    reconciled.assert_called_once()
                    saved = self.registry.get(run.id)
                    assert saved.journal_status is not None
                    self.assertEqual(saved.journal_status.revision, 3)
                    self.assertEqual(saved.observer_pending, permit)
                    self.assertIs(state.session, session)
                    receipts = [
                        item.model_dump()
                        for _, item in saved_facts(self.registry, run.id)
                        if item.source_id == fact.source_id
                    ]
                    self.assertEqual(receipts, [fact.model_dump()])
                    await send(None)
                    await reader
                finally:
                    release.set()
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)

        asyncio.run(exercise())

    def test_runtime_reader_exit_fences_effects_before_adapter_teardown(self) -> None:
        for cut, number in (("end", 2), ("error", 4)):
            with self.subTest(cut=cut):
                self._reader_exit_fences_effects(cut, number)

    def _bound_reader_run(self, number: int) -> tuple[Run, Path, FactSource, WorkerScope]:
        workspace = self.root / f"reader-{number}"
        workspace.mkdir()
        intake = detached_run(False).intake
        assert intake is not None
        queued = self.request(number)
        run = self.submit(
            queued.model_copy(
                update={
                    "intake": intake,
                    "request": queued.request.model_copy(update={"task": intake.proposal_id}),
                }
            )
            .transition("admitted", reserved=True, resource_id=str(workspace))
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0, start_attempt_id="a" * 32)
        )
        environment = Environment(self.root, run)
        environment.bind(str(workspace))
        scope = read_binding(environment.directory).worker_scope
        assert scope is not None
        return run, workspace, environment.fact_source(workspace), scope

    def test_explicit_reader_recovery_after_budget_exhaustion(self) -> None:
        for number, terminal, replace_at in (
            (2, False, "never"),
            (4, True, "never"),
            (6, False, "before"),
            (8, True, "after"),
        ):
            with self.subTest(terminal=terminal, replacement=replace_at):
                self._recover_reader(number, terminal, replace_at)

    def test_reader_recovery_preserves_owner_question_and_journal_wait(self) -> None:
        for number, wait in ((2, "question"), (4, "journal"), (6, "no-progress")):
            with self.subTest(wait=wait):
                self._recover_reader(number, False, "never", wait=wait)

    def _recover_reader(
        self, number: int, terminal: bool, replace_at: str, *, wait: str = ""
    ) -> None:
        run, workspace, source, scope = self._bound_reader_run(number)
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        self.registry.apply_fact_page(
            self.registry.fact_checkpoint(source),
            source,
            FactPage(start=0, head=1, facts=(fact,)),
            session=nullcontext(),
        )
        view = ObservationView(
            run_id=run.id,
            process="exited" if terminal else "alive",
            journal="fixture",
            worker_scope=scope,
            journal_status=JournalStatus(
                revision=1, status="completed" if terminal else "active", nodes={}, answers={}
            ),
            result=Result(outcome="completed", reason="sealed") if terminal else None,
        )
        starts: list[int] = []

        class Reader:
            sent = False

            async def receive(self) -> ObservationFrame | None:
                if len(starts) <= 2:
                    raise ObservationError("interrupted")
                if self.sent:
                    await asyncio.Event().wait()
                self.sent = True
                return ViewFrame(seq=1, kind="view", payload=View(control=view, artifact_head=0))

        @asynccontextmanager
        async def opener(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            starts.append(request.next_fact)
            yield Reader()

        with (
            ExitStack() as stack,
            patch.object(Environment, "reconcile", return_value=workspace),
            patch.object(Environment, "call") as writer,
        ):

            def owner() -> tuple[Host, _LiveWork]:
                sessions = stack.enter_context(ObservationSessions(opener, self.registry))
                checks = stack.enter_context(
                    WorkSlots[str, tuple[Environment, Resource]]("reader", 1)
                )
                idle = MagicMock()
                idle.take.return_value = None
                idle.occupied.return_value = False
                return Host(self.root), _LiveWork(sessions, checks, idle, idle, idle)

            host, live = owner()
            if wait == "question":
                question = Question(id="fixture", text="Continue?", opened_at=time.time())
                host.advance(run, "question", question=question, question_at=question.opened_at)
            if wait == "journal":
                host.hold(run, "Fixture journal warning")
            if wait == "no-progress":
                previous = JournalStatus(revision=0, status="active", nodes={}, answers={})
                host.hold(host.update(run, journal_status=previous), "Fixture journal warning")
                blocked = host.recovery_progress(self.registry.get(run.id))
                assert blocked.recovery_hold
            underlying = self.registry.get(run.id)

            def turn() -> set[str]:
                return host._service_live(live, [self.registry.get(run.id)], 0, 100.0)

            self._await_host(lambda: run.id in live.runs and live.runs[run.id].held, turn)
            held = self.registry.get(run.id)
            assert held.reader_recovery is not None
            self.assertNotIn("reader_recovery", held.public(detail=True))
            self.assertEqual(held.public()["next_action"], "recover")
            self.assertIsNone(held.observer_pending)
            if wait:
                self.assertEqual(
                    (held.reason, held.wait_reason), (underlying.reason, underlying.wait_reason)
                )
                if held.recovery_hold:
                    self.assertEqual(held.public()["reason"], held.reason)
                else:
                    self.assertIn("observation-interrupted", str(held.public()["reason"]))
            else:
                self.assertEqual(held.reason, "observation-interrupted")
                self.assertEqual(held.wait_reason, "manual")
            if replace_at == "before":
                stack.close()
                host, live = owner()
            turn()
            state = live.runs[run.id]
            self.assertTrue(state.held)
            self.assertEqual(starts, [1, 1])
            if held.question:
                held = answer(self.registry, run.id, Answer(question=held.question.id, text="yes"))
                host._deliver_live_owner_answer(
                    state, held, Environment(self.root, held), workspace
                )
                held = self.registry.get(run.id)
                assert held.owner_answer_delivery and held.owner_answer_delivery.confirmed
            with self.assertRaises(Invalid):
                recover_run(self.root, self.registry, held, automatic=True)
            with self.assertRaises(Invalid):
                recover_run(
                    self.root, self.registry, held, verify_unstarted="node", dispatch_id="dispatch"
                )
            if held.recovery_hold:
                writer.return_value = RecoveryReceipt(
                    scope=scope, state="alive", previous=Process(pid=1234, started="fixture")
                ).model_dump_json()
                held = recover_run(self.root, self.registry, held)
                writer.assert_called_once()
                self.assertEqual(writer.call_args.args[1], "managed-recover")
                self.assertIsNone(held.recovery_hold)
                self.assertEqual(held.reason, "observation-interrupted")
                turn()
                self.assertTrue(state.held)
                self.assertEqual(starts, [1, 1])
            requested = recover_run(self.root, self.registry, held)
            self.assertNotIn("reader_recovery", requested.public())
            if underlying.recovery_hold:
                self.assertIsNone(requested.reason)
                self.assertIsNone(requested.wait_reason)
            else:
                self.assertEqual(requested.reason, underlying.reason)
                self.assertEqual(requested.wait_reason, underlying.wait_reason)
            self.assertEqual(requested.question, underlying.question)
            self.assertEqual(requested.owner_answer_delivery, held.owner_answer_delivery)
            with self.assertRaises(Invalid):
                recover_run(self.root, self.registry, held)
            with self.assertRaises(Invalid):
                recover_run(self.root, self.registry, requested)
            if replace_at == "after":
                stack.close()
                host, live = owner()
            with patch.object(
                host, "_verify_live_resource", wraps=host._verify_live_resource
            ) as verify:
                self._await_host(lambda: self.registry.get(run.id).journal == "fixture", turn)
                self.assertGreaterEqual(verify.call_count, 1)
            state = live.runs[run.id]
            self.assertFalse(state.held)
            self.assertEqual(state.interruptions, 0)
            self.assertEqual(starts, [1, 1, 1])
            current = self.registry.get(run.id)
            self.assertIsNone(current.reader_recovery)
            self.assertEqual(current.operation, "archive" if terminal else "observation")
            self.assertEqual(current.result, view.result)
            self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 1)
            self.assertEqual(writer.call_count, 1 if underlying.recovery_hold else 0)

    def test_reader_recovery_requires_a_successful_post_request_probe(self) -> None:
        from factory.isolated_runs import worktree

        run, workspace, source, _ = self._bound_reader_run(2)
        permit, _ = self.registry.reserve_observer(source)
        self.registry.clear_observer(permit)
        host = Host(self.root)
        state = _LiveRun(_binding_key(run), interruptions=1)
        host._settle_delivery_outcome(run, state, "interrupted", retired=permit)
        held = self.registry.get(run.id)
        idle = MagicMock()
        idle.take.return_value = None
        sessions = MagicMock()
        with (
            WorkSlots[str, tuple[Environment, Resource]]("reader-probe", 1) as checks,
            patch.object(worktree, "location", return_value=workspace),
            patch.object(Environment, "call") as writer,
        ):
            live = _LiveWork(sessions, checks, idle, idle, idle)

            def probe(now: float) -> None:
                def turn() -> None:
                    host._observation_turn(live, state, self.registry.get(run.id), 0, now)

                turn()
                self._await_host(lambda: not checks.occupied(run.id), turn)

            with patch.object(worktree, "location", return_value=workspace / "missing"):
                probe(100.0)
            self.assertEqual(self.registry.get(run.id), held)
            with patch.object(worktree, "inspect", return_value=workspace):
                probe(103.0)
                self.assertTrue(state.held)
                requested = recover_run(self.root, self.registry, held)
            (workspace / ".git").touch()
            with patch.object(worktree, "_common", side_effect=OSError("temporary")) as verify:
                probe(103.1)
                probe(103.2)
                self.assertEqual(verify.call_count, 1)
            self.assertEqual(self.registry.get(run.id), requested)
            self.assertEqual(requested.public()["reason"], "observation-interrupted")
            self.assertEqual(requested.public()["next_action"], "wait")
            self.assertTrue(state.held)
            sessions.open.assert_not_called()
            with patch.object(worktree, "inspect", side_effect=OSError("temporary")):
                probe(106.0)
            self.assertEqual(self.registry.get(run.id), requested)
            with patch.object(worktree, "inspect", return_value=workspace):
                probe(109.0)
            self.assertIsNone(self.registry.get(run.id).reader_recovery)
            self.assertFalse(state.held)
            host._observation_turn(live, state, self.registry.get(run.id), 0, 109.1)
            sessions.open.assert_called_once_with(workspace, source)
            writer.assert_not_called()

    def test_reader_pause_does_not_defer_confirmed_resource_loss(self) -> None:
        run, _, source, _ = self._bound_reader_run(2)
        permit, _ = self.registry.reserve_observer(source)
        self.registry.clear_observer(permit)
        host = Host(self.root)
        state = _LiveRun(_binding_key(run), interruptions=1)
        host._settle_delivery_outcome(run, state, "interrupted", retired=permit)
        idle = MagicMock()
        idle.take.return_value = None
        checks = MagicMock()
        checks.take.return_value.result.side_effect = SandboxLost("confirmed loss")
        live = _LiveWork(MagicMock(), checks, idle, idle, idle)
        host._observation_turn(live, state, self.registry.get(run.id), 0, 100.0)
        current = self.registry.get(run.id)
        self.assertTrue(current.lost_resource)
        self.assertEqual(current.result, Result(outcome="failed", reason="confirmed loss"))

    def test_reader_recovery_requires_proof_and_the_same_uncontested_hold(self) -> None:
        run, workspace, source, scope = self._bound_reader_run(2)
        permit, _ = self.registry.reserve_observer(source)
        host = Host(self.root)
        state = _LiveRun(_binding_key(run), interruptions=1)
        host._hold_retirement(run, permit)
        unproved = self.registry.get(run.id)
        with (
            patch.object(Environment, "reconcile", return_value=workspace),
            patch.object(Environment, "call") as writer,
        ):
            with self.assertRaisesRegex(Invalid, "unproved"):
                recover_run(self.root, self.registry, unproved)
            self.assertEqual(self.registry.get(run.id), unproved)
            self.registry.clear_observer(permit)
            host._settle_delivery_outcome(
                self.registry.get(run.id),
                state,
                "interrupted",
                clear_retirement=True,
                retired=permit,
            )
            held = self.registry.get(run.id)
            recovery = held.reader_recovery
            assert recovery is not None
            expiry = QuestionExpiry(
                run_id=run.id,
                start_attempt_id=scope.start_attempt_id,
                question_id="q",
                dispatch_id="d" * 32,
                epoch=1,
                kind="owner",
            )
            for other in (
                held.model_copy(update={"observer_pending": permit}),
                held.model_copy(update={"reason": "another warning"}),
                held.model_copy(update={"result": Result(outcome="completed", reason="sealed")}),
                held.queue_expiry(expiry),
            ):
                with self.assertRaisesRegex(Invalid, "exact exhausted"):
                    recover_run(self.root, self.registry, other)
            with (
                patch.object(
                    Environment,
                    "fact_source",
                    return_value=source.model_copy(update={"generation": "a" * 64}),
                ),
                self.assertRaisesRegex(Invalid, "another Runtime"),
            ):
                recover_run(self.root, self.registry, held)
            stale = held.model_copy(
                update={"reader_recovery": recovery.model_copy(update={"nonce": "f" * 32})}
            )
            with self.assertRaisesRegex(Invalid, "changed during verification"):
                recover_run(self.root, self.registry, stale)
            self.assertEqual(self.registry.get(run.id), held)
            recover_run(self.root, self.registry, held)
            warning = self.registry.change(
                run.id,
                lambda r: r.model_copy(update={"reason": "another hold", "wait_reason": "manual"}),
            )
            host._resume_reader(state, warning, 100.0)
            self.assertEqual(self.registry.get(run.id), warning)
            stopped = self.registry.stop(run.id, "owner")
            host._resume_reader(state, stopped, 100.0)
            self.assertEqual(self.registry.get(run.id), stopped)
            self.assertTrue(state.held)
            self.assertEqual(state.interruptions, 2)
            writer.assert_not_called()

    def test_detached_reader_exhaustion_does_not_offer_local_recovery(self) -> None:
        run, source = self._started_container_reader(detached_run(False))
        permit, _ = self.registry.reserve_observer(source)
        self.registry.clear_observer(permit)
        state = _LiveRun(_binding_key(run), interruptions=1)
        Host(self.root)._settle_delivery_outcome(run, state, "interrupted", retired=permit)
        held = self.registry.get(run.id)
        self.assertTrue(state.held)
        self.assertEqual(held.reason, "observation-interrupted")
        self.assertIsNone(held.reader_recovery)
        self.assertNotEqual(held.public()["next_action"], "recover")

    def test_managed_recovery_preserves_concurrent_warning_with_active_reader(self) -> None:
        run, workspace, source, scope = self._bound_reader_run(2)
        permit, _ = self.registry.reserve_observer(source)
        held = self.registry.change(
            run.id,
            lambda r: r.model_copy(update={"reason": "Runtime hold", "wait_reason": "manual"}),
        )

        def recover(
            _resource: Resource, action: str, _scope: str, *, checkpoint: Callable[[], None]
        ) -> str:
            self.assertEqual(action, "managed-recover")
            checkpoint()
            self.registry.change(
                run.id, lambda r: r.model_copy(update={"reason": "another warning"})
            )
            return RecoveryReceipt(
                scope=scope, state="alive", previous=Process(pid=1234, started="fixture")
            ).model_dump_json()

        with (
            patch.object(Environment, "reconcile", return_value=workspace),
            patch.object(Environment, "call", side_effect=recover),
        ):
            current = recover_run(self.root, self.registry, held)
        self.assertEqual(current.reason, "another warning")
        self.assertEqual(current.wait_reason, "manual")
        self.assertEqual(current.observer_pending, permit)
        self.registry.clear_observer(permit)

    def test_host_classifies_retired_reader_once_without_resetting_failed_retries(self) -> None:
        cases: tuple[tuple[ErrorCode, int, int], ...] = (("binding", 2, 1), ("interrupted", 4, 2))
        for error, number, attempts in cases:
            with self.subTest(error=error):
                self._host_classifies_retired_reader(error, number, attempts)

    def _host_classifies_retired_reader(self, error: ErrorCode, number: int, attempts: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        entered = [Event() for _ in range(attempts)]
        release = [Event() for _ in range(attempts)]
        opened: list[int] = []

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationError(error)

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            attempt = len(opened)
            opened.append(attempt)
            try:
                yield Reader()
            finally:
                entered[attempt].set()
                await asyncio.to_thread(release[attempt].wait, 4)

        host = Host(self.root, open_observation=open_reader)
        with (
            ObservationSessions(open_reader, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch.object(host, "_verify_live_resource", return_value=(environment, workspace)),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)
            state = _LiveRun(_binding_key(run), route=(environment, workspace))
            live.runs[run.id] = state
            try:
                for attempt in range(attempts):
                    now = time.monotonic()
                    state.verified_until = state.reconcile_at = now + 10
                    host._receive_live(live, state, run, environment, workspace, now)
                    session = state.session
                    assert session is not None
                    self.assertTrue(entered[attempt].wait(1))
                    self.assertFalse(session.reader_done())
                    self.assertFalse(session.active())
                    host._receive_live(live, state, run, environment, workspace, now)
                    self.assertEqual(state.interruptions, attempt)
                    state.verified_until = 0
                    host._observation_turn(live, state, run, 0, now)
                    self.assertEqual(state.verified_until, now)
                    self.assertEqual(state.reconcile_at, now + 10)
                    self.assertEqual(state.interruptions, attempt)
                    self.assertEqual(len(opened), attempt + 1)
                    release[attempt].set()
                    self._await_host(session.reader_done, lambda: None)
                    closed = time.monotonic()
                    host._retire_reader(live, state, run, closed)
                    self.assertEqual(state.reconcile_at, closed)
                    self.assertIsNone(state.session)
                    self.assertEqual(state.interruptions, attempt + 1)
                self.assertEqual(self.registry.get(run.id).reason, f"observation-{error}")
                now = time.monotonic()
                state.verified_until = state.reconcile_at = now + 10
                for _ in range(3):
                    host._observation_turn(live, state, self.registry.get(run.id), 0, now)
                self.assertEqual(len(opened), attempts)
            finally:
                for gate in release:
                    gate.set()

    def _reader_exit_fences_effects(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        view = ObservationView(run_id=run.id, process="alive")
        ending, teardown, release, collecting, fenced = (Event() for _ in range(5))

        class Reader:
            first = True

            async def receive(self) -> ObservationFrame | None:
                if self.first:
                    self.first = False
                    return ViewFrame(
                        kind="view", seq=1, payload=View(control=view, artifact_head=0)
                    )
                await asyncio.to_thread(ending.wait, 2)
                if cut == "error":
                    raise ObservationError("interrupted")
                return None

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            try:
                yield Reader()
            finally:
                teardown.set()
                await asyncio.to_thread(release.wait, 2)

        async def collect() -> None:
            assert session is not None
            collecting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with self.assertRaises(StaleCheckpoint), session.guard():
                    self.fail("closed reader still permits file writes")
                fenced.set()
                raise

        taken: list[PendingFrame] = []
        with ObservationSessions(open_reader, self.registry) as sessions:
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None

            def take() -> bool:
                pending = session.take()
                if pending is None:
                    return False
                taken.append(pending)
                return True

            self._await_host(take, lambda: None)
            stamp = taken[0].received_at
            try:
                with session.applying_view(stamp):
                    self.assertTrue(sessions.start_file(session, collect))
                    self.assertTrue(collecting.wait(1))
                    ending.set()
                    self.assertTrue(teardown.wait(1))
                    self.assertTrue(fenced.wait(1))
                    self.assertFalse(session.reader_done())
                    with self.assertRaises(StaleCheckpoint), session.guard(view_at=stamp):
                        self.fail("closed reader still permits worker effects")
                    if cut == "end":
                        with session.view_guard(stamp):
                            pass
                    else:
                        with self.assertRaises(StaleCheckpoint), session.view_guard(stamp):
                            self.fail("failed reader still permits its current view")
            finally:
                release.set()
            self._await_host(session.reader_done, lambda: None)

    def test_delayed_worker_error_cannot_hold_a_run_under_a_new_observer(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        permit, _ = self.registry.reserve_observer(source)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = Session(permit, self.registry, loop, time.monotonic, notify_frame=Event().set)
        host = Host(self.root)
        entered, release = Event(), Event()

        def fail() -> None:
            entered.set()
            self.assertTrue(release.wait(2))
            raise OSError("Delayed error from the old grant")

        with ThreadPoolExecutor(1) as executor:
            effect = executor.submit(host._run_live_effect, run, session, time.monotonic(), fail)
            try:
                self.assertTrue(entered.wait(1))
                self.registry.clear_observer(permit)
                successor, _ = self.registry.reserve_observer(source)
            finally:
                release.set()
            with self.assertRaises(StaleCheckpoint):
                effect.result(timeout=1)
        current = Registry(self.root).get(run.id)
        self.assertEqual(current.stage, run.stage)
        self.assertEqual(current.observer_pending, successor)
        self.assertIsNone(current.reason)

    def test_managed_view_only_schedules_requested_worker_effects(self) -> None:
        run, workspace, source, scope = self._bound_reader_run(2)
        host = Host(self.root)
        environment = Environment(self.root, run)
        permit, _ = host.registry.reserve_observer(source)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = Session(permit, host.registry, loop, time.monotonic, notify_frame=Event().set)
        schedule = MagicMock(return_value=True)
        view = ObservationView(run_id=run.id, process="alive", worker_scope=scope)

        def apply(frame: ObservationView) -> None:
            host._apply_live_view(
                run.id,
                environment,
                workspace,
                session,
                time.monotonic(),
                frame,
                schedule_workers=schedule,
            )

        apply(view)
        schedule.assert_not_called()
        lease = Lease(run_id=run.id, dispatch="a" * 32, pool="native")
        for change in (
            {"worker_requests": [lease]},
            {"held_worker_requests": [lease.dispatch]},
            {"worker_confirmations_pending": [lease.dispatch]},
        ):
            schedule.reset_mock()
            apply(view.model_copy(update=change))
            schedule.assert_called_once()
        # The scheduled effect must recheck the permit even after an accepted view.
        host.registry.clear_observer(permit)
        with patch.object(host, "confirm_managed_workers") as confirm:
            schedule.call_args.args[0]()
            confirm.assert_not_called()

    def test_worker_view_skips_only_exact_proofs_with_durably_released_slots(self) -> None:
        run, _, source, scope = self._bound_reader_run(2)
        host = Host(self.root)
        registry = host.registry
        permit, _ = registry.reserve_observer(source)
        ticket = worker_ticket(scope, Lease(run_id=run.id, dispatch="a" * 32, pool="native"))
        binding = WorkerBinding(node_id="worker", handle="writer", generation=0)
        stopped = WorkerEvidence(
            ticket=ticket,
            status="effects_stopped",
            binding=binding,
            operation_key="b" * 64,
            proof_id="proof",
        )
        self.assertTrue(registry.request_worker_slot(ticket, 1))
        registry.confirm_worker_binding(ticket, binding)
        registry.reconcile_worker(stopped)  # Interrupted before releasing the slot.
        view = ObservationView(
            run_id=run.id, process="alive", worker_scope=scope, worker_evidence=[stopped]
        )
        with (
            registry.observer_writes(permit, nullcontext),
            patch.object(
                registry, "release_worker_slot", wraps=registry.release_worker_slot
            ) as release,
        ):
            host._reconcile_worker_evidence(run, view)
            release.assert_called_once_with(stopped)
            with patch.object(
                registry, "reconcile_worker", wraps=registry.reconcile_worker
            ) as replay:
                host._reconcile_worker_evidence(run, view)
                replay.assert_not_called()
            release.assert_called_once()
            with database(self.root) as db:
                db.execute("UPDATE worker_requests SET released_at=NULL")
            host._reconcile_worker_evidence(run, view)
            self.assertEqual(release.call_count, 2)
            for changed, error in (
                (stopped.model_copy(update={"proof_id": "new"}), "evidence conflicts"),
                (
                    stopped.model_copy(
                        update={"binding": binding.model_copy(update={"generation": 1})}
                    ),
                    "binding changed",
                ),
                (
                    stopped.model_copy(
                        update={"ticket": ticket.model_copy(update={"pool": "other"})}
                    ),
                    "changed worker ticket",
                ),
            ):
                with self.assertRaisesRegex(Invalid, error):
                    host._reconcile_worker_evidence(
                        run, view.model_copy(update={"worker_evidence": [changed]})
                    )
            other = scope.model_copy(
                update={"address": scope.address.model_copy(update={"factory_id": "other"})}
            )
            with self.assertRaisesRegex(Invalid, "another Runtime binding"):
                host._reconcile_worker_evidence(
                    run, view.model_copy(update={"worker_scope": other})
                )
        with database(self.root) as db:
            self.assertEqual(
                db.execute("SELECT status,released_at IS NOT NULL FROM worker_requests").fetchall(),
                [("released", 1)],
            )
        with (
            registry.observer_writes(permit, nullcontext, remaining=lambda: 0.0),
            self.assertRaises(StaleCheckpoint),
        ):
            host._reconcile_worker_evidence(run, view)

    def test_not_created_view_releases_a_grant_newer_than_the_host_snapshot(self) -> None:
        run, _, source, scope = self._bound_reader_run(2)
        host = Host(self.root)
        registry = host.registry
        permit, _ = registry.reserve_observer(source)
        ticket = worker_ticket(scope, Lease(run_id=run.id, dispatch="a" * 32, pool="native"))
        stopped = WorkerEvidence(
            ticket=ticket, status="not_created", operation_key="b" * 64, proof_id="proof"
        )
        untracked = WorkerEvidence(
            ticket=worker_ticket(scope, Lease(run_id=run.id, dispatch="c" * 32, pool="native")),
            status="not_created",
            operation_key="d" * 64,
            proof_id="untracked",
        )
        self.assertNotIn(ticket.dispatch_id, run.worker_admissions)
        self.assertTrue(registry.request_worker_slot(ticket, 1))
        registry.reconcile_worker(stopped)  # Interrupted before releasing the slot.
        view = ObservationView(
            run_id=run.id, process="alive", worker_scope=scope, worker_evidence=[untracked, stopped]
        )
        with (
            registry.observer_writes(permit, nullcontext),
            patch.object(
                registry, "release_worker_slot", wraps=registry.release_worker_slot
            ) as release,
        ):
            host._reconcile_worker_evidence(run, view)
            host._reconcile_worker_evidence(run, view)
            release.assert_called_once_with(stopped)
        with database(self.root) as db:
            self.assertEqual(
                db.execute("SELECT status,released_at IS NOT NULL FROM worker_requests").fetchall(),
                [("released", 1)],
            )

    def test_worker_view_keeps_order_for_multiple_reports_on_a_granted_ticket(self) -> None:
        run, _, source, scope = self._bound_reader_run(2)
        host = Host(self.root)
        registry = host.registry
        permit, _ = registry.reserve_observer(source)
        ticket = worker_ticket(scope, Lease(run_id=run.id, dispatch="a" * 32, pool="native"))
        self.assertTrue(registry.request_worker_slot(ticket, 1))
        binding = WorkerBinding(node_id="worker", handle="writer", generation=0)
        active = WorkerEvidence(ticket=ticket, status="active", binding=binding)
        unknown = WorkerEvidence(ticket=ticket, status="unknown", binding=binding)
        view = ObservationView(
            run_id=run.id, process="alive", worker_scope=scope, worker_evidence=[active]
        )
        with (
            registry.observer_writes(permit, nullcontext),
            patch.object(registry, "reconcile_worker", wraps=registry.reconcile_worker) as apply,
        ):
            host._reconcile_worker_evidence(run, view)
            host._reconcile_worker_evidence(run, view)
            apply.assert_called_once_with(active)
            host._reconcile_worker_evidence(
                run, view.model_copy(update={"worker_evidence": [unknown, active]})
            )
            self.assertEqual(
                [call.args[0] for call in apply.call_args_list], [active, unknown, active]
            )
            current = registry.get(run.id).worker_admissions[ticket.dispatch_id]
            self.assertEqual(current.evidence, active)
            registry.release_workers(run.id, [ticket.dispatch_id])
            with self.assertRaisesRegex(Invalid, "reservation has not been granted"):
                host._reconcile_worker_evidence(run, view)

    def test_worker_rpc_rechecks_withdrawn_ticket_without_a_run_stage_change(self) -> None:
        base, environment, workspace = self._started_worktree(2)
        run = self.registry.change(
            base.id,
            lambda current: current.model_copy(
                update={"start_attempt_id": "a" * 32, "pilot_bundle_sha256": "b" * 64}
            ),
        )
        factory_id = self.registry.project_id()
        assert factory_id is not None and run.start_attempt_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(workspace),
            start_attempt_id=run.start_attempt_id,
        )
        host = Host(self.root)

        def acknowledge(
            _workspace: Path, _action: str, payload: str, *, checkpoint: Callable[[], None]
        ) -> str:
            checkpoint()
            return payload

        leases = [Lease(run_id=run.id, dispatch=mark * 32, pool="author") for mark in "123"]
        view = ObservationView(run_id=run.id, process="alive", worker_scope=scope)
        with patch("factory.isolated_runs.host.load_worker_limits", return_value={"author": 3}):
            with patch.object(environment, "call", side_effect=acknowledge):
                host.admit_managed_workers(
                    run,
                    environment,
                    workspace,
                    view.model_copy(update={"worker_requests": [leases[0]]}),
                )
            for lease, before_send in zip(leases[1:], (True, False), strict=True):
                ticket = worker_ticket(scope, lease)

                def withdraw(
                    _workspace: Path,
                    action: str,
                    payload: str,
                    *,
                    checkpoint: Callable[[], None],
                    expected: WorkerTicket = ticket,
                    before_transport: bool = before_send,
                ) -> str:
                    self.assertEqual(action, "worktree-grant")
                    self.assertEqual(WorkerTicket.model_validate_json(payload), expected)
                    if not before_transport:
                        checkpoint()
                    observe_worker(
                        self.registry,
                        WorkerEvidence(
                            ticket=expected,
                            status="not_created",
                            operation_key="1" * 64,
                            proof_id="2" * 64,
                        ),
                    )
                    self.assertEqual(self.registry.get(run.id).stage, run.stage)
                    if before_transport:
                        checkpoint()
                    return payload

                with (
                    patch.object(environment, "call", side_effect=withdraw),
                    self.assertRaisesRegex(StaleCheckpoint, "Worker authority changed"),
                ):
                    host.admit_managed_workers(
                        run,
                        environment,
                        workspace,
                        view.model_copy(update={"worker_requests": [lease]}),
                    )
                admission = self.registry.get(run.id).worker_admissions[lease.dispatch]
                assert admission.evidence is not None
                self.assertEqual(admission.evidence.status, "not_created")
        ticket = worker_ticket(scope, leases[0])
        self._worker_effect_read_obeys_view_deadline(workspace, run, ticket)
        binding = WorkerBinding(node_id="write-label", handle="fixture", generation=0)
        self.registry.confirm_worker_binding(ticket, binding)
        old_view = WorkerEvidence(ticket=ticket, status="active")
        observe_worker(self.registry, old_view)
        bound = self.registry.get(run.id).worker_admissions[ticket.dispatch_id]
        self.assertEqual(bound.binding, binding)
        self.assertIsNone(bound.evidence)
        with self.assertRaisesRegex(Invalid, "Worker observation binding differs"):
            observe_worker(
                self.registry,
                WorkerEvidence(
                    ticket=ticket,
                    status="not_created",
                    operation_key="1" * 64,
                    proof_id="2" * 64,
                ),
            )
        confirmation_view = view.model_copy(
            update={
                "worker_evidence": [
                    WorkerEvidence(ticket=ticket, status="active", binding=binding)
                ],
                "worker_confirmations_pending": [ticket.dispatch_id],
            }
        )

        def withdraw_confirmation(
            _workspace: Path, action: str, payload: str, *, checkpoint: Callable[[], None]
        ) -> str:
            self.assertEqual(action, "worktree-confirm")
            checkpoint()
            observe_worker(
                self.registry,
                WorkerEvidence(
                    ticket=ticket,
                    status="effects_stopped",
                    binding=binding,
                    operation_key="1" * 64,
                    proof_id="2" * 64,
                ),
            )
            return payload

        with (
            patch.object(environment, "call", side_effect=withdraw_confirmation),
            self.assertRaisesRegex(StaleCheckpoint, "Worker authority changed"),
        ):
            host.confirm_managed_workers(run, environment, workspace, confirmation_view)

    def _worker_effect_read_obeys_view_deadline(
        self, workspace: Path, run: Run, ticket: WorkerTicket
    ) -> None:
        source = FactSource(
            address=ticket.scope.address,
            resource_id=str(workspace),
            start_attempt_id=ticket.scope.start_attempt_id,
        )
        permit, _ = self.registry.reserve_observer(source)
        remaining = [1.5]

        def check() -> None:
            with self.registry.observer_writes(permit, nullcontext, remaining=lambda: remaining[0]):
                self.registry.check_worker_grant(ticket)

        with database(self.root, control=True) as writer, ThreadPoolExecutor(1) as executor:
            writer.execute("BEGIN EXCLUSIVE")
            with self.assertRaisesRegex(StaleCheckpoint, "store was busy"):
                executor.submit(check).result(timeout=0.5)
        exact = registry_module._worker_admission

        def expire_after_read(
            db: Connection, current: Run, granted: WorkerTicket
        ) -> WorkerAdmission:
            admission = exact(db, current, granted)
            remaining[0] = 0
            return admission

        with (
            patch.object(registry_module, "_worker_admission", expire_after_read),
            self.assertRaisesRegex(StaleCheckpoint, "expired during Control write"),
        ):
            check()
        self.assertEqual(self.registry.get(run.id).stage, run.stage)
        self.registry.clear_observer(permit)

    def test_held_local_recovery_does_not_block_a_neighbors_urgent_stop(self) -> None:
        first, first_environment, first_path = self._started_worktree(2)
        neighbor, neighbor_environment, neighbor_path = self._started_worktree(4)
        entered, release, stopped = Event(), Event(), Event()

        class Reader:
            def __init__(self, observed: bool) -> None:
                self.sent = not observed

            async def receive(self) -> ObservationFrame | None:
                if not self.sent:
                    self.sent = True
                    view = ObservationView(run_id=first.id, process="exited", abrupt_exit=True)
                    return ViewFrame(
                        kind="view", seq=1, payload=View(control=view, artifact_head=0)
                    )
                await asyncio.Event().wait()
                raise AssertionError("held observer must be cancelled")

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader(request.source.address.run_id == first.id)

        def recover(run: Run) -> None:
            self.assertEqual(run.id, first.id)
            self.assertIsNotNone(time_left())
            entered.set()
            self.assertTrue(release.wait(4))

        def command(_resource: Resource, action: str, *_args: str, **_kwargs: object) -> str:
            if action == "observe":
                return ObservationView(run_id=neighbor.id, process="alive").model_dump_json()
            self.assertEqual(action, "stop")
            stopped.set()
            return ObservationView(
                run_id=neighbor.id, process="exited", stop_applied=True
            ).model_dump_json()

        routes = {
            first.id: (first_environment, first_path),
            neighbor.id: (neighbor_environment, neighbor_path),
        }
        host = Host(self.root, open_observation=open_reader)
        with (
            ObservationSessions(open_reader, self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 2) as checks,
            WorkSlots[str, None]("test-metrics", 2) as metrics,
            WorkSlots[str, None]("test-worker", 2) as workers,
            WorkSlots[str, None]("test-command", 2) as commands,
            patch.object(host, "_verify_live_resource", side_effect=lambda run: routes[run.id]),
            patch("factory.isolated_runs.host.bound_project_locations", return_value=MagicMock()),
            patch.object(host, "recover_local_exit", side_effect=recover),
            patch.object(neighbor_environment, "call", side_effect=command),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)

            def turn() -> set[str]:
                return host._service_live(
                    live, self.registry.list(open_only=True), 0, time.monotonic()
                )

            try:
                self._await_host(entered.is_set, turn)
                self.registry.stop(neighbor.id, "Neighbor's urgent stop")
                self._await_host(stopped.is_set, turn)
                self.assertTrue(workers.occupied(first.id))
            finally:
                release.set()

    def test_inherited_local_permit_waits_for_both_supervised_children(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        nonce = "a" * 32
        path = environment.directory.parent / "observer-lifetime" / f"{nonce}.lock"
        path.parent.mkdir(mode=0o700)
        descriptor, identity = lock_observer_file(path, None)
        permit = ObserverReservation(source=source, nonce=nonce, local_file=identity)
        self.registry.reserve_observer(source, permit)
        children = """
import sys, time
from pathlib import Path
ready, release = map(Path, sys.argv[1:])
ready.touch()
deadline = time.monotonic() + 8
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
ready.with_suffix(".done").touch()
"""
        gates = [self.root / "reader-release", self.root / "collector-release"]
        started = [gate.with_suffix(".ready") for gate in gates]
        with (
            ExitStack() as supervisors,
            ObservationSessions(MagicMock(), self.registry, owns_local_transport=True) as fresh,
            os.fdopen(descriptor, "rb") as owner,
        ):
            processes = [
                supervisors.enter_context(
                    subprocess.Popen(
                        supervised_observer(
                            sys.executable,
                            (sys.executable, "-I", "-c", children, str(ready), str(gate)),
                            8,
                            stdin=True,
                            lifetime_fd=descriptor,
                        ),
                        stdin=subprocess.PIPE,
                        pass_fds=(descriptor,),
                    )
                )
                for ready, gate in zip(started, gates, strict=True)
            ]
            try:
                self._await_host(lambda: all(path.is_file() for path in started), lambda: None)
                owner.close()
                for process in processes:
                    process.kill()
                    process.wait(timeout=2)
                self.assertFalse(fresh.retire_inherited(permit))
                gates[0].touch()
                self._await_host(started[0].with_suffix(".done").is_file, lambda: None)
                self.assertFalse(fresh.retire_inherited(permit))
                self.assertEqual(self.registry.get(run.id).observer_pending, permit)
                gates[1].touch()
                self._await_host(lambda: fresh.retire_inherited(permit), lambda: None)
                self.assertIsNone(self.registry.get(run.id).observer_pending)
                self.assertFalse(path.exists())
            finally:
                for gate in gates:
                    gate.touch()
        descriptor, identity = lock_observer_file(path, None)
        replacement = permit.model_copy(update={"local_file": identity})
        self.registry.reserve_observer(source, replacement)
        with os.fdopen(descriptor, "rb"):
            path.unlink()
            path.touch(mode=0o600, exist_ok=False)
        with ObservationSessions(MagicMock(), self.registry, owns_local_transport=True) as fresh:
            self.assertFalse(fresh.retire_inherited(replacement))
        self.assertEqual(self.registry.get(run.id).observer_pending, replacement)

    def test_local_owner_reproves_after_its_uncertain_teardown(self) -> None:
        for cut, number in (("original", 2), ("inode", 4), ("permit", 6)):
            with self.subTest(cut=cut):
                self._local_owner_reproves(cut, number)

    def _local_owner_reproves(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        source = environment.fact_source(workspace)
        ready = self.root / f"holder-{number}.ready"
        release = self.root / f"holder-{number}.release"
        holders: list[subprocess.Popen[bytes]] = []
        holder_program = """
import sys, time
from pathlib import Path
ready, release = map(Path, sys.argv[1:])
ready.touch()
deadline = time.monotonic() + 8
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
"""

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationRetirementUnknown()

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            descriptor = local_observer_fd.get()
            assert descriptor is not None
            holders.append(
                subprocess.Popen(
                    (sys.executable, "-I", "-c", holder_program, str(ready), str(release)),
                    pass_fds=(descriptor,),
                )
            )
            yield Reader()

        checked = False
        outcome = (
            nullcontext() if cut == "original" else self.assertRaises(ObservationRetirementUnknown)
        )
        with (
            outcome,
            ObservationSessions(open_reader, self.registry, owns_local_transport=True) as sessions,
        ):
            session = sessions.open(workspace, source)
            assert session is not None and session.lifetime_fd is not None
            descriptor = session.lifetime_fd
            permit = session.reservation
            path = environment.directory.parent / "observer-lifetime" / f"{permit.nonce}.lock"
            try:
                self._await_host(ready.is_file, lambda: None)
                self._await_host(session.reader_done, lambda: None)
                with self.assertRaises(ObservationRetirementUnknown):
                    sessions.close(run.id)
                self.assertIsNone(session.lifetime_fd)
                self.assertEqual(self.registry.get(run.id).observer_pending, permit)
                with ExitStack() as reused:
                    references = [
                        reused.enter_context((self.root / f"unrelated-{number}").open("ab"))
                        for _ in range(8)
                    ]
                    self.assertIn(descriptor, {stream.fileno() for stream in references})
                    with self.assertRaises(ObservationRetirementUnknown):
                        sessions.close(run.id)
                    for stream in references:
                        os.fstat(stream.fileno())
                if cut == "inode":
                    path.unlink()
                    path.touch(mode=0o600, exist_ok=False)
                successor = permit
                if cut == "permit":
                    self.registry.clear_observer(permit)
                    successor, _ = self.registry.reserve_observer(source)
                release.touch()
                holders[0].wait(timeout=2)
                if cut == "original":
                    self.assertTrue(sessions.close(run.id))
                    self.assertTrue(session.local_retirement_reproved)
                    self.assertIsNone(self.registry.get(run.id).observer_pending)
                    self.assertFalse(path.exists())
                else:
                    with self.assertRaises(ObservationRetirementUnknown):
                        sessions.close(run.id)
                    self.assertEqual(self.registry.get(run.id).observer_pending, successor)
                    self.assertTrue(path.is_file())
                checked = True
            finally:
                release.touch()
                for child in holders:
                    child.wait(timeout=2)
        self.assertTrue(checked)

    def test_local_preflight_cancellation_cannot_submit_after_fd_detach(self) -> None:
        _, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        checking, release, returned, submitted = (Event() for _ in range(4))

        def preflight() -> None:
            checking.set()
            release.wait(3)
            returned.set()

        @asynccontextmanager
        async def open_reader(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[ObservationReader]:
            await asyncio.to_thread(preflight)
            submitted.set()
            yield MagicMock(spec=ObservationReader)

        with ObservationSessions(open_reader, self.registry, owns_local_transport=True) as sessions:
            session = sessions.open(workspace, source)
            assert session is not None
            try:
                self.assertTrue(checking.wait(1))
                session.fence()
                self._await_host(session.reader_done, lambda: None)
                self.assertTrue(sessions.close(source.address.run_id))
                self.assertTrue(session.local_retirement_reproved)
                self.assertIsNone(session.lifetime_fd)
                self.assertIsNone(self.registry.get(source.address.run_id).observer_pending)
            finally:
                release.set()
            self.assertTrue(returned.wait(1))
            self.assertFalse(submitted.is_set())

    def test_local_reproof_preserves_delivery_outcome_and_the_retry_budget(self) -> None:
        for cut, number, attempts in (
            ("failure", 2, 2),
            ("protocol", 4, 1),
            ("cancel", 6, 1),
            ("normal", 8, 1),
        ):
            with self.subTest(cut=cut):
                self._local_reproof_outcome(cut, number, attempts)

    def _local_reproof_outcome(self, cut: str, number: int, attempts: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        entered = Event()
        host = Host(self.root)

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                entered.set()
                if cut == "failure":
                    raise ObservationRetirementUnknown()
                if cut == "protocol":
                    raise ObservationError("binding")
                await asyncio.Event().wait()
                raise AssertionError("held reader must be cancelled")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            try:
                yield Reader()
            finally:
                if cut in {"cancel", "protocol"}:
                    raise ObservationRetirementUnknown()

        with ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions:
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            state = _LiveRun(_binding_key(run))
            for attempt in range(attempts):
                entered.clear()
                session = sessions.open(workspace, environment.fact_source(workspace))
                assert session is not None
                state.session = session
                self.assertTrue(entered.wait(1))
                if cut in {"cancel", "normal"}:
                    session.fence()
                self._await_host(session.reader_done, lambda: None)
                host._retire_reader(live, state, self.registry.get(run.id), time.monotonic())
                self.assertIsNone(state.session)
                self.assertEqual(session.local_retirement_reproved, cut != "normal")
                self.assertEqual(
                    state.interruptions, attempt + 1 if cut in {"failure", "protocol"} else 0
                )
                self.assertIsNone(self.registry.get(run.id).observer_pending)
            expected = {"failure": "observation-interrupted", "protocol": "observation-binding"}
            self.assertEqual(self.registry.get(run.id).reason, expected.get(cut))
            self.assertEqual(state.held, cut in expected)

    def test_local_reproof_does_not_clear_an_unrelated_hold_or_latch_a_removed_one(self) -> None:
        for cut, number in (("existing", 2), ("replaced", 4), ("cleared", 6)):
            with self.subTest(cut=cut):
                self._local_reproof_hold(cut, number)

    def _local_reproof_hold(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        host = Host(self.root)
        retained: list[int] = []
        retirement = "Previous observation execution retirement is unknown"
        unrelated = "Answer delivery is still unproved"
        changes = {"reason": unrelated, "wait_reason": "owner"}

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationRetirementUnknown()

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            descriptor = local_observer_fd.get()
            assert descriptor is not None
            retained.append(os.dup(descriptor))
            yield Reader()

        if cut == "existing":
            run = self.registry.change(run.id, lambda current: current.model_copy(update=changes))
        with ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions:
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            state = _LiveRun(_binding_key(run), session=session, held=cut == "existing")
            try:
                self._await_host(session.reader_done, lambda: None)
                host._retire_reader(live, state, self.registry.get(run.id), time.monotonic())
                self.assertTrue(state.retirement_pending)
                self.assertEqual(
                    self.registry.get(run.id).reason, unrelated if cut == "existing" else retirement
                )
                if cut == "cleared":
                    self.registry.change(
                        run.id,
                        lambda current: current.model_copy(
                            update={"reason": None, "wait_reason": None}
                        ),
                    )
            finally:
                for descriptor in retained:
                    os.close(descriptor)
            apply = host.registry.apply

            def interleave(observed: Run, mutate: Callable[[Run], Run], **kwargs: Any) -> Run:
                if (
                    cut == "replaced"
                    and observed.reason == retirement
                    and observed.observer_pending is None
                ):
                    self.registry.change(run.id, lambda current: current.model_copy(update=changes))
                return apply(observed, mutate, **kwargs)

            with patch.object(host.registry, "apply", side_effect=interleave):
                host._retire_reader(live, state, self.registry.get(run.id), time.monotonic())
            final = self.registry.get(run.id)
            self.assertIsNone(final.observer_pending)
            self.assertEqual(final.reason, None if cut == "cleared" else unrelated)
            self.assertEqual(final.wait_reason, None if cut == "cleared" else "owner")
            self.assertEqual(state.held, cut == "existing")
            self.assertFalse(state.retirement_pending)
            self.assertIsNone(state.session)

    def test_local_collector_reproof_charges_two_failed_deliveries(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        environment.directory.chmod(0o700)
        atomic_json(
            environment.directory / "start.json", environment.binding(str(workspace)).model_dump()
        )
        attempted: list[int] = []

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("idle reader must be cancelled")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader()

        async def fail_collection(output: ReceiverOutput, *_args: object, **_kwargs: object) -> int:
            descriptor = local_observer_fd.get()
            assert descriptor is not None
            attempted.append(descriptor)
            output.started()
            raise ObservationRetirementUnknown()

        host = Host(self.root, open_observation=opener)
        state = _LiveRun(_binding_key(run), artifact_head=1)
        with (
            ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions,
            patch.object(environment, "reconcile", return_value=workspace),
            patch("factory.isolated_runs.environment.pipe_receiver", side_effect=fail_collection),
        ):
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            for index in range(2):
                session = sessions.open(workspace, environment.fact_source(workspace))
                assert session is not None
                state.session = session
                host._receive_live(live, state, run, environment, workspace, time.monotonic())

                def collection_finished(active: Session = session) -> bool:
                    return not active.file_running

                self._await_host(collection_finished, lambda: None)
                with self.assertRaises(ObservationRetirementUnknown):
                    host._receive_live(live, state, run, environment, workspace, time.monotonic())
                self.assertEqual(state.interruptions, index)
                self._await_host(
                    lambda: state.session is None,
                    lambda: host._retire_reader(
                        live, state, self.registry.get(run.id), time.monotonic()
                    ),
                )
                self.assertTrue(session.local_retirement_reproved)
                self.assertEqual(state.interruptions, index + 1)
                self.assertIsNone(state.file_result)
                self.assertIsNone(self.registry.get(run.id).observer_pending)
            self.assertEqual(len(attempted), 2)
            self.assertTrue(state.held)
            self.assertEqual(self.registry.get(run.id).reason, "observation-interrupted")

    def test_local_delivery_outcome_combines_eof_collector_and_protocol_errors(self) -> None:
        for cut, number in (
            ("file-first", 2),
            ("eof-first", 4),
            ("directed", 6),
            ("protocol", 8),
        ):
            with self.subTest(cut=cut):
                self._local_holder_outcomes(cut, number)

    def test_invalid_collection_receipt_survives_reader_end_in_both_orders(self) -> None:
        for eof_first, number in ((False, 2), (True, 4)):
            with self.subTest(eof_first=eof_first):
                self._invalid_collection_receipt(eof_first, number)

    def test_host_fact_gap_reports_fatal_delivery_only_after_reader_retirement(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        teardown, release = (Event() for _ in range(2))
        fact = LedgerFact(source_id=ledger_source_id(run.id, 1), kind="reserved", data={"at": 1})
        gap = PageFrame(kind="page", seq=1, payload=FactPage(start=1, head=2, facts=(fact,)))

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                return gap

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            try:
                yield Reader()
            finally:
                teardown.set()
                await asyncio.to_thread(release.wait, 2)

        host = Host(self.root, open_observation=opener)
        source = environment.fact_source(workspace)
        with ObservationSessions(opener, self.registry) as sessions:
            session = sessions.open(workspace, source)
            assert session is not None
            state = _LiveRun(
                _binding_key(run),
                session=session,
                route=(environment, workspace),
                verified_until=time.monotonic() + 3,
                reconcile_at=time.monotonic() + 3,
            )
            lane = MagicMock()
            lane.take.return_value = None
            live = _LiveWork(sessions, lane, lane, lane, lane)

            def turn() -> None:
                host._observation_turn(live, state, self.registry.get(run.id), 0, time.monotonic())

            try:
                self._await_host(teardown.is_set, turn)
                self.assertEqual(state.interruptions, 0)
                self.assertIsNone(self.registry.get(run.id).reason)
                self.assertEqual(self.registry.get(run.id).observer_pending, session.reservation)
            finally:
                release.set()
            self._await_host(lambda: state.session is None, turn)
            current = self.registry.get(run.id)
            self.assertEqual(
                (current.reason, current.wait_reason), ("observation-invalid", "manual")
            )
            self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 0)
            self.assertIsNone(current.observer_pending)
            self.assertEqual(state.interruptions, 1)

    def _invalid_collection_receipt(self, eof_first: bool, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        environment.directory.chmod(0o700)
        atomic_json(
            environment.directory / "start.json", environment.binding(str(workspace)).model_dump()
        )
        collecting, eof, teardown, release = (Event() for _ in range(4))

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.to_thread(eof.wait, 2)
                return None

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            try:
                yield Reader()
            finally:
                teardown.set()
                await asyncio.to_thread(release.wait, 2)

        async def wrong_receipt(output: ReceiverOutput, *_args: object, **_kwargs: object) -> int:
            output.started()
            collecting.set()
            if eof_first:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # The command's already-issued receipt completes as EOF cancels the wait.
                    pass
            wrong = CollectReceipt(request="a" * 64, sha256="b" * 64, size=12)
            await output.stdout(wrong.model_dump_json().encode())
            output.retired()
            return 0

        host = Host(self.root, open_observation=opener)
        with (
            ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions,
            patch.object(environment, "reconcile", return_value=workspace),
            patch("factory.isolated_runs.environment.pipe_receiver", side_effect=wrong_receipt),
        ):
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            state = _LiveRun(
                _binding_key(run),
                session=session,
                route=(environment, workspace),
                artifact_head=1,
                verified_until=time.monotonic() + 3,
                reconcile_at=time.monotonic() + 3,
            )
            lane = MagicMock()
            lane.take.return_value = None
            live = _LiveWork(sessions, lane, lane, lane, lane)

            def turn() -> None:
                host._observation_turn(live, state, self.registry.get(run.id), 0, time.monotonic())

            try:
                turn()
                self.assertTrue(collecting.wait(1))
                if eof_first:
                    eof.set()
                self._await_host(lambda: not session.file_running, lambda: None)
                turn()
                self.assertTrue(teardown.wait(1))
                self.assertEqual(state.interruptions, 0)
                self.assertFalse(state.held)
                current = self.registry.get(run.id)
                self.assertIsNone(current.reason)
                self.assertEqual(current.observer_pending, session.reservation)
            finally:
                eof.set()
                release.set()
            self._await_host(session.reader_done, lambda: None)
            turn()
            current = self.registry.get(run.id)
            self.assertIsNone(current.observer_pending)
            self.assertEqual(
                (current.reason, current.wait_reason), ("observation-invalid", "manual")
            )
            self.assertEqual((state.interruptions, state.artifact_next), (1, 0))
            self.assertTrue(state.held)
            self.assertIsNone(state.session)
            self.assertIsNone(state.file_result)

    def _local_holder_outcomes(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        ending, collecting, timing_out, fail = (Event() for _ in range(4))
        retained: list[int] = []

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.to_thread(ending.wait, 2)
                if cut == "protocol":
                    raise ObservationError("binding")
                return None

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            try:
                yield Reader()
            finally:
                if cut == "protocol":
                    raise ObservationRetirementUnknown()

        async def collect() -> None:
            descriptor = local_observer_fd.get()
            assert descriptor is not None
            retained.append(os.dup(descriptor))
            collecting.set()
            if cut == "directed":
                try:
                    await asyncio.Event().wait()
                finally:
                    raise ObservationRetirementUnknown()
            if cut == "eof-first":
                async with asyncio.timeout(0):
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        timing_out.set()
                        await asyncio.to_thread(fail.wait, 2)
                        raise ObservationRetirementUnknown() from None
            await asyncio.to_thread(fail.wait, 2)
            raise ObservationRetirementUnknown()

        host = Host(self.root, open_observation=opener)
        state = _LiveRun(_binding_key(run))
        with ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions:
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            state.session = session
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            try:
                self.assertTrue(sessions.start_file(session, collect))
                self.assertTrue(collecting.wait(1))
                if cut in {"file-first", "protocol"}:
                    fail.set()
                    self._await_host(lambda: not session.file_running, lambda: None)
                if cut == "eof-first":
                    self.assertTrue(timing_out.wait(1))
                ending.set()
                self._await_host(session.reader_done, lambda: None)
                fail.set()
                self._await_host(lambda: not session.file_running, lambda: None)
                host._retire_reader(live, state, self.registry.get(run.id), time.monotonic())
                self.assertTrue(state.retirement_pending)
                self.assertEqual(state.interruptions, 0)
                if cut == "protocol":
                    self.registry.change(
                        run.id,
                        lambda current: current.model_copy(
                            update={
                                "reason": "Owner verification remains open",
                                "wait_reason": "owner",
                            }
                        ),
                    )
            finally:
                ending.set()
                fail.set()
                for descriptor in retained:
                    os.close(descriptor)
            host._retire_reader(live, state, self.registry.get(run.id), time.monotonic())
            self.assertIsNone(state.session)
            self.assertFalse(state.retirement_pending)
            self.assertEqual(state.interruptions, 0 if cut == "directed" else 1)
            self.assertEqual(state.held, cut == "protocol")
            current = self.registry.get(run.id)
            if cut == "protocol":
                self.assertEqual(current.reason, "Owner verification remains open")
                self.assertEqual(current.wait_reason, "owner")
            else:
                self.assertIsNone(current.reason)

    def test_observer_close_preserves_only_confirmed_file_progress(self) -> None:
        for cut, number in (("committed", 2), ("deferred", 4), ("failed", 6)):
            with self.subTest(cut=cut):
                self._close_with_file_progress(cut, number)

    def test_replaced_live_binding_retires_the_old_permit_without_its_fatal_outcome(self) -> None:
        for cut, number in (("inherited", 2), ("durable", 4), ("during-record", 6)):
            with self.subTest(cut=cut):
                self._retire_replaced_live_binding(cut, number)

    def test_busy_replaced_local_session_cleans_only_its_prior_retirement_reason(self) -> None:
        for cut, number in (("empty", 2), ("retirement", 4), ("owner", 6)):
            with self.subTest(cut=cut):
                self._busy_replaced_local_session(cut, number)

    def _busy_replaced_local_session(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        retained: list[int] = []
        retirement = "Previous observation execution retirement is unknown"
        unrelated = "Answer delivery is still unproved"

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationError("binding")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            descriptor = local_observer_fd.get()
            assert descriptor is not None
            retained.append(os.dup(descriptor))
            try:
                yield Reader()
            finally:
                raise ObservationRetirementUnknown()

        host = Host(self.root, open_observation=opener)
        with ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions:
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            lane = MagicMock()
            lane.occupied.return_value = False
            live = _LiveWork(sessions, lane, lane, lane, lane)
            old = _LiveRun(_binding_key(run), session=session)
            live.runs[run.id] = old
            try:
                self._await_host(session.reader_done, lambda: None)
                if cut == "retirement":
                    host._retire_reader(live, old, run, time.monotonic())
                    self.assertEqual(self.registry.get(run.id).reason, retirement)
                changes: dict[str, str] = {"start_attempt_id": "a" * 32}
                if cut == "owner":
                    changes.update(reason=unrelated, wait_reason="owner")
                changed = self.registry.change(
                    run.id, lambda current: current.model_copy(update=changes)
                )
                host._sync_live_run(live, run.id, changed)
                replacement = live.runs[run.id]
                self.assertTrue(replacement.inherited_pending)
                host._reap_live_run(live, run.id, replacement, changed)
                self.assertTrue(replacement.retirement_pending)
                blocked = self.registry.get(run.id)
                self.assertEqual(blocked.observer_pending, session.reservation)
                self.assertEqual(
                    (blocked.reason, blocked.wait_reason),
                    {
                        "empty": (None, None),
                        "retirement": (retirement, "manual"),
                        "owner": (unrelated, "owner"),
                    }[cut],
                )
            finally:
                for descriptor in retained:
                    os.close(descriptor)
            host._reap_live_run(live, run.id, replacement, self.registry.get(run.id))
            settled = self.registry.get(run.id)
            self.assertTrue(session.local_retirement_reproved)
            self.assertIsNone(settled.observer_pending)
            self.assertEqual(settled.start_attempt_id, "a" * 32)
            self.assertEqual(
                (settled.reason, settled.wait_reason),
                (unrelated, "owner") if cut == "owner" else (None, None),
            )
            self.assertEqual(replacement.interruptions, 0)
            self.assertFalse(replacement.held)

    def _retire_replaced_live_binding(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                raise ObservationError("binding")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader()

        def replace() -> Run:
            return self.registry.change(
                run.id, lambda row: row.model_copy(update={"start_attempt_id": "a" * 32})
            )

        host = Host(self.root, open_observation=opener)
        with ObservationSessions(opener, self.registry) as sessions:
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            self._await_host(session.reader_done, lambda: None)
            lane = MagicMock()
            lane.occupied.return_value = False
            live = _LiveWork(sessions, lane, lane, lane, lane)
            state = _LiveRun(_binding_key(run), session=session)
            live.runs[run.id] = state
            if cut == "inherited":
                changed = replace()
                host._sync_live_run(live, run.id, changed)
                replacement = live.runs[run.id]
                self.assertTrue(replacement.inherited_pending)
                self.assertIs(replacement.session, session)
                host._reap_live_run(live, run.id, replacement, changed)
            elif cut == "durable":
                replace()
                host._retire_reader(live, state, run, time.monotonic())
                replacement = state
            else:
                original = host.registry.apply

                def interleave(observed: Run, mutate: Callable[[Run], Run], **kwargs: Any) -> Run:
                    replace()
                    return original(observed, mutate, **kwargs)

                with patch.object(host.registry, "apply", side_effect=interleave):
                    host._retire_reader(live, state, run, time.monotonic())
                host._sync_live_run(live, run.id, self.registry.get(run.id))
                replacement = live.runs[run.id]
            current = self.registry.get(run.id)
            self.assertIsNone(current.observer_pending)
            self.assertIsNone(current.reason)
            self.assertEqual(current.operation, "observation")
            self.assertEqual(current.start_attempt_id, "a" * 32)
            self.assertEqual(replacement.interruptions, 0)
            self.assertFalse(replacement.held)

    def _close_with_file_progress(self, cut: str, number: int) -> None:
        run, environment, workspace = self._started_worktree(number)
        host = Host(self.root)
        completed: Future[tuple[int, bool]] = Future()

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("held reader must be cancelled")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            yield Reader()

        async def collect() -> None:
            completed.set_result((0, True) if cut == "deferred" else (2, False))
            if cut == "failed":
                raise ObservationRetirementUnknown()

        with ObservationSessions(opener, self.registry, owns_local_transport=True) as sessions:
            session = sessions.open(workspace, environment.fact_source(workspace))
            assert session is not None
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            state = _LiveRun(
                _binding_key(run), session=session, file_result=completed, interruptions=1
            )
            self.assertTrue(sessions.start_file(session, collect))
            self._await_host(lambda: not session.file_running, lambda: None)
            self._await_host(
                lambda: state.session is None,
                lambda: host._retire_reader(
                    live, state, self.registry.get(run.id), time.monotonic()
                ),
            )
            self.assertEqual(state.artifact_next, 2 if cut == "committed" else 0)
            self.assertEqual(state.deferred_artifact, 0 if cut == "deferred" else None)
            self.assertEqual(state.interruptions, {"committed": 0, "deferred": 1, "failed": 2}[cut])
            self.assertIsNone(state.file_result)

    def test_both_host_owner_modes_stop_while_automatic_publication_is_held(self) -> None:
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                self._publication_does_not_delay_stop(persistent)

    def _publication_does_not_delay_stop(self, persistent: bool) -> None:
        number = 4 if persistent else 2
        run, _, workspace = self._started_worktree(number)
        historical = self.request(number + 10)
        publication = historical.model_copy(
            update={
                "request": historical.request.model_copy(
                    update={"delivery": BranchDelivery(branch="fixture")}
                )
            }
        )
        opened, entered, release, stopped = Event(), Event(), Event(), Event()

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                await asyncio.Event().wait()
                raise AssertionError("observer should retire")

        class EndFixture(Exception):
            pass

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            opened.set()
            yield Reader()

        host = Host(self.root, open_observation=opener)

        def pending() -> list[Run]:
            self.assertFalse(entered.is_set() and not release.is_set())
            return [publication] if opened.is_set() and not entered.is_set() else []

        def publish(*_args: object, **_keywords: object) -> None:
            entered.set()
            if not release.wait(2):
                raise AssertionError("fixture did not unblock publication")

        def invoke(
            environment: Environment,
            resource: Resource,
            action: str,
            *details: str,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            self.assertEqual(resource, workspace)
            if checkpoint is not None:
                checkpoint()
            if action == "stop":
                result = stop_receiver(environment.directory, details[0])
                stopped.set()
                return result.model_dump_json()
            self.assertEqual(action, "observe")
            return read_observation(environment.directory).model_dump_json()

        service = host._service_live

        def drive(live: _LiveWork, runs: list[Run], neighbors: int, now: float) -> set[str]:
            if persistent and stopped.is_set() and release.is_set():
                raise EndFixture()
            return service(live, [item for item in runs if item.id == run.id], neighbors, now)

        with (
            patch.object(Environment, "call", autospec=True, side_effect=invoke),
            patch.object(
                host,
                "_verify_live_resource",
                side_effect=lambda r: (Environment(self.root, r), workspace),
            ),
            patch.object(
                registry_module, "_pending_publication", side_effect=lambda _db: pending()
            ),
            patch.object(host, "_service_admission"),
            patch.object(host, "_service_live", side_effect=drive),
            patch.object(host, "has_pending_work", side_effect=lambda _: not stopped.is_set()),
            patch.object(host, "tick"),
            patch("factory.isolated_runs.host.publish_result", side_effect=publish),
            ThreadPoolExecutor(1) as executor,
        ):
            owner = executor.submit(host.serve, persistent=persistent)
            try:
                self.assertTrue(entered.wait(2), "fixture never reached publication")
                self.registry.stop(run.id, "stop during held publication")
                self.assertTrue(stopped.wait(0.25), "publication blocked verified stop")
                self.assertFalse(release.is_set())
            finally:
                release.set()
            if persistent:
                with self.assertRaises(EndFixture):
                    owner.result(3)
            else:
                owner.result(3)
        self.assertIsNone(self.registry.get(run.id).observer_pending)

    def test_remote_owner_answer_unknown_publication_is_not_retried(self) -> None:
        for published in (False, True):
            with self.subTest(published=published):
                self._remote_owner_answer_cut(published)

    def _remote_owner_answer_cut(self, published: bool) -> None:
        number = 1 if published else 3
        target = HostTarget(
            name="fixture", origin="https://a.example.invalid", key_env="FIXTURE_KEY"
        )
        queued = self.remote(number, target)
        question = Question(id=f"question-{number}", text="Continue?", opened_at=time.time())
        resource = SandboxResource(id=f"runtime-{number}", run_id=queued.id, image="fixture:one")
        attempt = f"{number:032x}"
        run = self.registry.change(
            queued.id,
            lambda current: (
                current.transition("admitted", reserved=True, resource_id=resource.id)
                .transition("ready", prepared_at=1.0)
                .transition(
                    "started", started_at=2.0, start_attempt_id=attempt, start_confirmed=True
                )
                .transition("question", question=question, question_at=question.opened_at)
            ),
        )
        reply = Answer(question=question.id, text="yes")
        run = answer(self.registry, run.id, reply)
        factory_id = self.registry.project_id()
        assert factory_id is not None
        source = FactSource(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=resource.id,
            start_attempt_id=attempt,
        )
        environment = create_autospec(Environment, instance=True)
        sandbox = create_autospec(OpenSandboxAdapter, instance=True)
        environment.sandbox = sandbox
        environment.fact_source.return_value = source
        sandbox.write_file.side_effect = OSError("fixture lost remote upload response")
        sandbox.read_file.side_effect = OSError("publication proof unavailable")

        Host(self.root)._deliver_live_owner_answer(_LiveRun(()), run, environment, resource)
        pending = Registry(self.root).get(run.id).owner_answer_delivery
        assert pending is not None
        self.assertFalse(pending.confirmed)
        self.assertNotIn(
            "owner_answer_delivery", Registry(self.root).get(run.id).public(detail=True)
        )

        if published:
            sandbox.read_file.side_effect = None
            sandbox.read_file.return_value = reply.model_dump_json().encode()
        restarted = Host(self.root)
        restarted._deliver_live_owner_answer(
            _LiveRun(()), Registry(self.root).get(run.id), environment, resource
        )
        current = Registry(self.root).get(run.id).owner_answer_delivery
        assert current is not None
        self.assertEqual(current.confirmed, published)
        self.assertEqual(current.nonce, pending.nonce)
        sandbox.write_file.assert_called_once()

    def test_queued_fence_does_not_interrupt_transport_exit_proof(self) -> None:
        for number, cut in enumerate(("eof", "frame", "unknown"), 1):
            with self.subTest(cut=cut):
                self._queued_reader_fence(number, cut)

    def _queued_reader_fence(self, number: int, cut: str) -> None:
        run, resource, source = self._started_sandbox(number)
        fenced, exited = Event(), Event()
        unknown = cut == "unknown"

        async def execute(output: observation_transport.ObservationSession) -> int:
            output.started()
            ready = Ready(source=source, requested_start=0, protocol="factory-observation/1")
            view = View(
                control=ObservationView(run_id=run.id, process="unstarted"), artifact_head=0
            )
            await output.stdout(
                encode_observation_frame(ReadyFrame(kind="ready", seq=0, payload=ready))
            )
            try:
                await output.stdout(
                    encode_observation_frame(ViewFrame(kind="view", seq=1, payload=view))
                )
                if cut != "eof":
                    await asyncio.Event().wait()
                end = EndFrame(kind="end", seq=2, payload=End(reason="lease", sent_until=0))
                await output.stdout(encode_observation_frame(end))
                return 0
            except asyncio.CancelledError:
                if unknown:
                    raise ObservationRetirementUnknown() from None
                raise
            finally:
                exited.set()

        @asynccontextmanager
        async def opener(
            _resource: Resource, request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[ObservationReader]:
            await record_execution("fixture-observer")
            async with observation_transport.observation_session(request, execute) as transport:

                class Reader:
                    async def receive(self) -> ObservationFrame | None:
                        frame = await transport.receive()
                        if frame is None or (cut != "eof" and isinstance(frame, ViewFrame)):
                            # Queue cancellation without yielding until _pull exits the reader.
                            sessions._sessions[run.id].fence()
                            fenced.set()
                        return frame

                yield Reader()

        host = Host(self.root)
        with ExitStack() as stack:
            sessions = stack.enter_context(ObservationSessions(opener, self.registry))
            session = sessions.open(resource, source)
            assert session is not None
            self._await_host(session.reader_done, session.take)
            self.assertTrue(fenced.is_set() and exited.is_set())
            self.assertTrue(session.reader_ending())
            self.assertIsNone(session.take())
            with self.assertRaises(StaleCheckpoint), session.guard():
                self.fail("fenced reader still permits effects")
            live = _LiveWork(sessions, MagicMock(), MagicMock(), MagicMock(), MagicMock())
            state = _LiveRun(_binding_key(run), session=session)
            self.assertEqual(host._close_live_reader(live, run.id, state, run), not unknown)
            current = self.registry.get(run.id)
            self.assertEqual(current.observer_pending, session.reservation if unknown else None)
            self.assertEqual(current.wait_reason, "manual" if unknown else None)
            if unknown:
                with self.assertRaises(ObservationRetirementUnknown):
                    stack.close()

    def test_repeat_cancel_during_transport_close_keeps_pending_reservation(self) -> None:
        run, environment, workspace = self._started_worktree(2)
        source = environment.fact_source(workspace)
        reading, closing, cancelled_during_close = Event(), Event(), Event()
        release = asyncio.Event()
        closing_task: asyncio.Task[None] | None = None

        class Reader:
            async def receive(self) -> ObservationFrame | None:
                reading.set()
                await asyncio.Event().wait()
                raise AssertionError("reader should retire")

        @asynccontextmanager
        async def opener(
            _resource: Resource, _request: ObservationRequest, *, record_execution: RecordExecution
        ) -> AsyncIterator[Reader]:
            nonlocal closing_task
            try:
                yield Reader()
            finally:
                closing_task = asyncio.current_task()
                closing.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled_during_close.set()
                    raise

        with ExitStack() as stack:
            sessions = stack.enter_context(ObservationSessions(opener, self.registry))
            try:
                active = sessions.open(workspace, source)
                assert active is not None
                expected = active.reservation
                self.assertTrue(reading.wait(1))
                self.assertFalse(sessions.close(run.id))
                self.assertTrue(closing.wait(1))
                assert closing_task is not None
                closing_task.get_loop().call_soon_threadsafe(closing_task.cancel)
                self.assertTrue(cancelled_during_close.wait(1), "transport close was not cancelled")
                self._await_host(active.reader_done, lambda: None)
                with self.assertRaises(ObservationRetirementUnknown):
                    sessions.close(run.id)
            finally:
                sessions._loop.call_soon_threadsafe(release.set)
            with self.assertRaises(ObservationRetirementUnknown):
                stack.close()
        self.assertEqual(
            Registry(self.root).get(run.id).observer_pending,
            expected,
        )
        with self.assertRaises(StaleCheckpoint):
            Registry(self.root).reserve_observer(source)

    def test_published_owner_answer_does_not_skip_the_worker_expiry_effect(self) -> None:
        target = HostTarget(
            name="fixture", origin="https://a.example.invalid", key_env="FIXTURE_KEY"
        )
        queued = self.remote(1, target)
        resource = SandboxResource(id="fixture", run_id=queued.id, image="fixture:one")
        owner = Question(id="owner-question", text="Owner?", opened_at=100.0)
        worker = PilotQuestionView(
            id="worker-question",
            text="Worker?",
            purpose="choice",
            dispatch_id="b" * 32,
            epoch=0,
            opened_at=101.0,
            delivery="open",
        )
        run = self.registry.change(
            queued.id,
            lambda current: (
                current.transition("admitted", reserved=True, resource_id=resource.id)
                .transition("ready", prepared_at=1)
                .transition(
                    "started",
                    started_at=2,
                    start_confirmed=True,
                    start_attempt_id="a" * 32,
                    answer_timeout=10,
                )
                .transition(
                    "question", question=owner, question_at=owner.opened_at, questions=(worker,)
                )
            ),
        )
        reply = Answer(question=owner.id, text="owner")
        with patch("factory.isolated_runs.host.time.time", return_value=109.0):
            run = answer(self.registry, run.id, reply)
        environment = create_autospec(Environment, instance=True)
        effect = self.root / "worker-stop.json"

        def dispatch(
            selected: Resource,
            action: str,
            payload: str,
            *,
            checkpoint: Callable[[], None],
        ) -> str:
            self.assertEqual(selected, resource)
            self.assertEqual(action, "question-expiry")
            checkpoint()
            command = QuestionExpiry.model_validate_json(payload)
            self.assertEqual(
                (command.question_id, command.dispatch_id, command.epoch),
                (worker.id, worker.dispatch_id, worker.epoch),
            )
            atomic_json(effect, {"command": command.command_id})
            return ExpiryReceipt(command=command, applied=True).model_dump_json()

        environment.call.side_effect = dispatch
        host = Host(self.root)
        with (
            ObservationSessions(MagicMock(), self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
            patch("factory.isolated_runs.host.time.time", return_value=111.0),
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)
            now = time.monotonic()
            state = _LiveRun(
                _binding_key(run),
                owner_answer=reply,
                route=(environment, resource),
                verified_until=now + 4,
            )
            live.poll_due = False
            host._offer_command(live, state, run, now, {})
            self.assertFalse(commands.occupied(run.id))
            live.poll_due = True
            host._offer_command(live, state, run, now, {})
            self.assertTrue(commands.occupied(run.id))

            def complete() -> bool:
                receipt = commands.take(run.id)
                if receipt is None:
                    return False
                receipt.result()
                return True

            self._await_host(complete, lambda: None)
        latest = self.registry.get(run.id)
        self.assertEqual(latest.stop_reason, TIMEOUT_REASON)
        self.assertIsNone(latest.pending_expiry)
        expected = run.worker_expiry(worker, 111.0)
        assert expected is not None
        self.assertEqual(json.loads(effect.read_bytes())["command"], expected.command_id)
        environment.call.assert_called_once()

    def test_verified_stop_bypasses_remote_answer_retry_cooldown(self) -> None:
        target = HostTarget(
            name="fixture", origin="https://a.example.invalid", key_env="FIXTURE_KEY"
        )
        queued = self.remote(1, target)
        question = Question(id="owner-question", text="Owner?", opened_at=100.0)
        resource = SandboxResource(id="fixture", run_id=queued.id, image="fixture:one")
        attempt = "a" * 32
        run = self.registry.change(
            queued.id,
            lambda current: (
                current.transition("admitted", reserved=True, resource_id=resource.id)
                .transition("ready", prepared_at=1.0)
                .transition(
                    "started",
                    started_at=2.0,
                    start_confirmed=True,
                    start_attempt_id=attempt,
                    answer_timeout=1,
                )
                .transition("question", question=question, question_at=question.opened_at)
            ),
        )
        reply = Answer(question=question.id, text="owner response")
        with patch("factory.isolated_runs.host.time.time", return_value=100.2):
            run = answer(self.registry, run.id, reply)
        project = self.registry.project_id()
        assert project is not None
        source = FactSource(
            address=RunAddress(factory_id=project, run_id=run.id),
            resource_id=resource.id,
            start_attempt_id=attempt,
        )
        pending = self.registry.begin_owner_answer_delivery(run, source)
        before = self.registry.get(run.id)
        receipt = StartReceipt(run_id=run.id, resource_id=resource.id, start_attempt_id=attempt)
        environment = create_autospec(Environment, instance=True)
        environment.managed = False
        sandbox = create_autospec(OpenSandboxAdapter, instance=True)
        sandbox.read_file.side_effect = OSError("fixture owner publication still unknown")
        environment.sandbox = sandbox
        environment.fact_source.return_value = source
        environment.observe.return_value = Observation(
            run_id=run.id, process="alive", start_receipt=receipt
        )
        stopped = Event()
        effect = self.root / "stop.json"

        def stop(
            selected: Resource, action: str, reason: str, *, checkpoint: Callable[[], None]
        ) -> str:
            self.assertEqual((selected, action, reason), (resource, "stop", "verified user stop"))
            checkpoint()
            atomic_json(effect, {"reason": reason})
            stopped.set()
            return ObservationView(
                run_id=run.id, process="exited", start_receipt=receipt, stop_applied=True
            ).model_dump_json()

        second = Question(id="owner-second", text="Next?", opened_at=100.25)
        second_reply = Answer(question=second.id, text="second response")
        published = self.root / "answer.json"

        def publish(
            selected: Resource, path: str, payload: bytes, *, checkpoint: Callable[[], None]
        ) -> None:
            self.assertEqual(selected, resource)
            self.assertTrue(path.endswith("/answer.json"))
            checkpoint()
            self.assertEqual(Answer.model_validate_json(payload), second_reply)
            published.write_bytes(payload)

        sandbox.write_file.side_effect = publish
        environment.call.side_effect = stop
        host = Host(self.root)
        with (
            ObservationSessions(MagicMock(), self.registry) as sessions,
            WorkSlots[str, tuple[Environment, Resource]]("test-resource", 1) as checks,
            WorkSlots[str, None]("test-metrics", 1) as metrics,
            WorkSlots[str, None]("test-worker", 1) as workers,
            WorkSlots[str, None]("test-command", 1) as commands,
        ):
            live = _LiveWork(sessions, checks, metrics, workers, commands)
            now = time.monotonic()
            state = _LiveRun(
                _binding_key(run),
                route=(environment, resource),
                verified_until=now + 4,
            )
            host._offer_command(live, state, before, now, {})
            self.assertTrue(commands.occupied(run.id))
            self._await_host(
                lambda: not commands.occupied(run.id),
                lambda: host._offer_command(live, state, before, now, {}),
            )
            sandbox.read_file.assert_called_once()
            retry = state.owner_retry
            assert retry is not None
            self.assertEqual(retry[0], question.id)
            self.assertGreater(retry[1], now + 0.05)
            worker_completed = Event()
            self.assertTrue(commands.start(run.id, worker_completed.set))
            self.assertTrue(worker_completed.wait(1))
            self._await_host(
                lambda: not commands.occupied(run.id),
                lambda: host._offer_command(live, state, before, now + 0.025, {}),
            )
            self.assertEqual(state.owner_retry, retry)
            sandbox.read_file.assert_called_once()
            environment.call.assert_not_called()
            sandbox.write_file.assert_not_called()
            fresh = self.registry.change(
                run.id,
                lambda current: current.model_copy(
                    update={"question": second, "question_at": second.opened_at}
                ),
            )
            with patch("factory.isolated_runs.host.time.time", return_value=100.5):
                accepted = answer(self.registry, fresh.id, second_reply)
                self.assertEqual(accepted.deadline(second.opened_at), 101.25)
                host._offer_command(live, state, accepted, now + 0.05, {})
                self.assertTrue(
                    commands.occupied(run.id), "old cooldown delayed a distinct question"
                )
                self._await_host(
                    lambda: not commands.occupied(run.id),
                    lambda: host._offer_command(
                        live, state, self.registry.get(run.id), now + 0.05, {}
                    ),
                )
            self.assertEqual(Answer.model_validate_json(published.read_bytes()), second_reply)
            sandbox.write_file.assert_called_once()
            with self.assertRaises(StaleCheckpoint):
                self.registry.reconcile_owner_answer_delivery(pending, published=True)
            current = self.registry.get(run.id).owner_answer_delivery
            assert current is not None
            self.assertEqual(current.question_id, second.id)
            self.assertTrue(current.confirmed)
            requested = self.registry.stop(run.id, "verified user stop")
            host._offer_command(live, state, requested, now + 0.10, {})
            self.assertTrue(stopped.wait(0.2), "owner-answer cooldown delayed verified stop")

            def completed_stop() -> bool:
                finished = commands.take(run.id)
                if finished is None:
                    return False
                finished.result()
                return self.registry.get(run.id).result is not None

            self._await_host(completed_stop, lambda: None)
        self.assertEqual(json.loads(effect.read_bytes()), {"reason": "verified user stop"})
        environment.call.assert_called_once()

    def _artifact_source(
        self, number: int, run_id: str, workspace: Path, *, owner: Registry
    ) -> FactSource:
        run = self.request(number).model_copy(
            update={
                "id": run_id,
                "mode": "worktree",
                "resource_id": str(workspace),
                "reserved": True,
                "prepared_at": 1.0,
            }
        )
        owner.submit(run.request, run.config_path, lambda: run)
        return Environment(owner.root, run).fact_source(workspace)

    def test_private_artifacts_recheck_session_stream_and_rollback_then_survive_loss(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        run = fixture.init()["run_id"]
        source = self._artifact_source(2, run, fixture.root, owner=self.registry)
        peer_id = "run-000000000004"
        peer = self._artifact_source(4, peer_id, fixture.root, owner=self.registry)
        runs = current_database().runs
        folder = f".factory/memory/history/{run}"
        report = Artifact(
            f"{folder}/report.md",
            "report",
            b"raw report",
            "work",
            "a" * 32,
            document={"report": {"outcome": "PASS"}, "structured": "independent marker"},
        )
        runs.store_artifact(fixture.root, run, report)
        runs.store_artifact(
            fixture.root, run, Artifact(f"{folder}/alias", "attachment", b"raw report")
        )
        runs.store_artifact(fixture.root, run, Artifact(f"{folder}/more", "attachment", b"more"))
        window = ArtifactRange(0, 3, limit=2)
        with runs.collect_artifacts(fixture.root, run, window) as (reply, chunks):
            assert isinstance(reply, ArtifactPage)
            data = b"".join(chunks)
        expected = self.registry.artifact_checkpoint(source)
        self.assertFalse(expected.placement.same_file)
        self.assertEqual(data, b"raw reportraw report")
        self.assertEqual(expected.next_artifact, 0)
        self.assertIsNotNone(reply.entries[0].descriptor.document_id)

        with self.assertRaisesRegex(Invalid, "another Runtime binding"):
            self.registry.apply_artifact_page(
                self.registry.artifact_checkpoint(peer),
                source,
                window,
                reply,
                io.BytesIO(data),
                session=nullcontext(),
            )
        for rejected, cause in (
            (data[:-1], "Incomplete"),
            (data + b"!", "Extra bytes"),
            (b"!" + data[1:], "digest mismatch"),
        ):
            with self.assertRaisesRegex(Invalid, cause):
                self.registry.apply_artifact_page(
                    expected, source, window, reply, io.BytesIO(rejected), session=nullcontext()
                )
        wrong_path = replace(
            reply.entries[0],
            descriptor=replace(
                reply.entries[0].descriptor,
                path=f".factory/memory/history/{peer_id}/report.md",
            ),
        )
        with self.assertRaisesRegex(Invalid, "run owner"):
            self.registry.apply_artifact_page(
                expected,
                source,
                window,
                replace(reply, entries=(wrong_path, reply.entries[1])),
                io.BytesIO(data),
                session=nullcontext(),
            )

        rival = Registry(self.root)
        verify_stream = artifacts.verify_stream

        def change_after_preflight(entries: Any, stream: io.BytesIO) -> None:
            verify_stream(entries, stream)
            stream.write(b"!")
            stream.seek(0)

        with (
            patch.object(artifacts, "verify_stream", side_effect=change_after_preflight),
            self.assertRaisesRegex(Invalid, "changed while saving"),
        ):
            self.registry.apply_artifact_page(
                expected, source, window, reply, io.BytesIO(data), session=nullcontext()
            )
        self.assertEqual(rival.artifact_checkpoint(source), expected)

        @contextmanager
        def stale_session() -> Iterator[None]:
            raise StaleCheckpoint("Fixture observer session invalidated")
            yield

        with self.assertRaisesRegex(StaleCheckpoint, "session invalidated"):
            self.registry.apply_artifact_page(
                expected, source, window, reply, io.BytesIO(data), session=stale_session()
            )
        put_body = artifacts._put_body
        interrupted = 0

        def interrupt_second(*args: Any, **kwargs: Any) -> None:
            nonlocal interrupted
            interrupted += 1
            if interrupted == 2:
                self.assertEqual(rival.artifact_checkpoint(source).next_artifact, 0)
                with database(self.root, control=True) as independent:
                    self.assertEqual(
                        independent.execute("SELECT count(*) FROM artifact_blobs").fetchone(), (0,)
                    )
                raise OSError("interrupted after one link")
            put_body(*args, **kwargs)

        with (
            patch.object(artifacts, "_put_body", side_effect=interrupt_second),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.registry.apply_artifact_page(
                expected, source, window, reply, io.BytesIO(data), session=nullcontext()
            )
        self.assertEqual(rival.artifact_checkpoint(source), expected)

        @contextmanager
        def session() -> Iterator[None]:
            yield
            self.assertEqual(rival.artifact_checkpoint(source).next_artifact, 2)
            with database(self.root, control=True) as independent:
                independent.execute("BEGIN")
                self.assertEqual(artifacts.verified_incoming(independent, run), reply.entries)
                for table in (
                    "runs",
                    "closed_runs",
                    "teacher_jobs",
                    "telemetry_feed",
                    "graph_documents",
                ):
                    self.assertEqual(
                        independent.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,)
                    )

        def commit_fact_after_byte_check(entries: Any, stream: io.BytesIO) -> None:
            verify_stream(entries, stream)
            fact = LedgerFact(source_id=ledger_source_id(run, 0), kind="reserved", data={"at": 1})
            rival.apply_fact_page(
                expected.fact,
                source,
                FactPage(start=0, head=1, facts=(fact,)),
                session=nullcontext(),
            )

        with patch.object(artifacts, "verify_stream", side_effect=commit_fact_after_byte_check):
            self.assertEqual(
                self.registry.apply_artifact_page(
                    expected, source, window, reply, io.BytesIO(data), session=session()
                ),
                2,
            )
        self.assertEqual(rival.fact_checkpoint(source).next_fact, 1)
        with self.assertRaisesRegex(StaleCheckpoint, "position changed"):
            rival.apply_artifact_page(
                expected, source, window, reply, io.BytesIO(data), session=nullcontext()
            )
        reopened = Registry(self.root)
        committed = reopened.artifact_checkpoint(source)
        self.assertEqual(
            reopened.apply_artifact_page(
                committed, source, window, reply, io.BytesIO(data), session=nullcontext()
            ),
            2,
        )
        changed = replace(
            reply.entries[0], descriptor=replace(reply.entries[0].descriptor, node_id="other")
        )
        with self.assertRaisesRegex(Invalid, "different descriptors"):
            reopened.apply_artifact_page(
                committed,
                source,
                window,
                replace(reply, entries=(changed, reply.entries[1])),
                io.BytesIO(data),
                session=nullcontext(),
            )
        with database(self.root, control=True) as db:
            db.execute("UPDATE artifact_blobs SET body=?", (b"bad report",))
        with self.assertRaisesRegex(Invalid, "body content mismatch"):
            reopened.apply_artifact_page(
                committed, source, window, reply, io.BytesIO(data), session=nullcontext()
            )
        with database(self.root, control=True) as db:
            db.execute("UPDATE artifact_blobs SET body=?", (b"raw report",))

        late_window = ArtifactRange(2, 3)
        with runs.collect_artifacts(fixture.root, run, late_window) as (late, chunks):
            late_data = b"".join(chunks)
        reopened.change(run, lambda current: current.model_copy(update={"lost_resource": True}))
        with self.assertRaisesRegex(StaleCheckpoint, "binding changed"):
            reopened.apply_artifact_page(
                committed, source, late_window, late, io.BytesIO(late_data), session=nullcontext()
            )
        with database(self.root, control=True) as independent:
            independent.execute("BEGIN")
            self.assertEqual(artifacts.verified_incoming(independent, run), reply.entries)
            self.assertEqual(
                independent.execute("SELECT body FROM artifact_blobs").fetchall(),
                [(b"raw report",)],
            )
            self.assertEqual(artifacts.verified_incoming(independent, peer_id), ())

    def test_closed_into_separate_owner_verifies_documents_tail_and_other_links_atomically(
        self,
    ) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        run = fixture.init()["run_id"]
        source = self._artifact_source(2, run, fixture.root, owner=self.registry)
        neighbor = self._artifact_source(4, "run-000000000004", fixture.root, owner=self.registry)
        runs = current_database().runs
        folder = f".factory/memory/history/{run}"
        report_document = {"report": {"outcome": "PASS"}, "structured": "distinct from the file"}
        runs.store_artifact(
            fixture.root,
            run,
            Artifact(
                f"{folder}/report", "report", b"bytes", "work", "a" * 32, document=report_document
            ),
        )
        big = b"L" * (ARTIFACT_PAGE_BYTES + 1)
        runs.store_artifact(fixture.root, run, Artifact(f"{folder}/big", "attachment", big))
        window = ArtifactRange(0, 2)
        with runs.collect_artifacts(fixture.root, run, window) as (first, chunks):
            assert isinstance(first, ArtifactPage)
            self.assertEqual(first.end, 1)
            self.registry.apply_artifact_page(
                self.registry.artifact_checkpoint(source),
                source,
                window,
                first,
                io.BytesIO(b"".join(chunks)),
                session=nullcontext(),
            )
        checkpoint = self.registry.artifact_checkpoint(source)
        neighbor_entry = replace(
            first.entries[0],
            descriptor=replace(
                first.entries[0].descriptor,
                path=f".factory/memory/history/{neighbor.address.run_id}/attachment",
                kind="attachment",
                document_id=None,
            ),
        )
        neighbor_window = ArtifactRange(0, 1)
        self.registry.apply_artifact_page(
            self.registry.artifact_checkpoint(neighbor),
            neighbor,
            neighbor_window,
            ArtifactPage(neighbor.address.run_id, neighbor_window, 1, (neighbor_entry,)),
            io.BytesIO(b"bytes"),
            session=nullcontext(),
        )
        deferred_window = ArtifactRange(1, 2)
        with runs.collect_artifacts(fixture.root, run, deferred_window) as (deferred, chunks):
            assert isinstance(deferred, ArtifactDeferred)
            self.assertEqual(list(chunks), [])
            self.assertEqual(deferred.first.descriptor.size, len(big))
            self.assertEqual(
                self.registry.apply_artifact_page(
                    checkpoint, source, deferred_window, deferred, None, session=nullcontext()
                ),
                1,
            )
        self.assertEqual(self.registry.artifact_checkpoint(source), checkpoint)
        final_window = ArtifactRange(1, 2, limit=1, byte_limit=len(big))
        tail = self.enterContext(tempfile.TemporaryFile())
        with read_only(), database(fixture.root) as db:
            db.execute("BEGIN")
            last = artifacts.collect(db, run, final_window)
            assert isinstance(last, ArtifactPage)
            with closing(artifacts.original_bytes(db, last)) as interrupted:
                self.assertEqual(next(interrupted), big[:ARTIFACT_CHUNK_BYTES])
            with closing(artifacts.original_bytes(db, last)) as chunks:
                for chunk in chunks:
                    tail.write(chunk)
        self.assertIsNone(next(interrupted, None))
        self.assertEqual(tail.tell(), len(big))
        tail.seek(0)
        artifacts.verify_stream(last.entries, tail)
        entries = first.entries + last.entries
        with database(fixture.root) as db:
            artifact_document = ArtifactDocument(
                *db.execute(
                    "SELECT kind,id,payload FROM graph_documents WHERE id=?",
                    (first.entries[0].descriptor.document_id,),
                ).fetchone()
            )

        def promote(documents: tuple[ArtifactDocument, ...], *, abort: bool = False) -> None:
            # The empty destination parent is supplied by I on this connection.
            tail.seek(0)
            with database(self.root, control=True) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """INSERT INTO runs(run_id,status,revision,workspace,current,origin)
                       VALUES (?,'completed',0,'synthetic',0,'managed')""",
                    (run,),
                )
                artifacts.promote(db, run, entries, documents, tail)
                with database(self.root, control=True) as independent:
                    self.assertEqual(artifacts.verified_incoming(independent, run), first.entries)
                    self.assertEqual(artifacts.committed_head(independent, run), 0)
                if abort:
                    raise OSError("abort result transition")

        with self.assertRaisesRegex(Invalid, "documents differ"):
            promote(())
        with self.assertRaisesRegex(Invalid, "digest mismatch"):
            promote((replace(artifact_document, payload="{}"),))
        with self.assertRaisesRegex(OSError, "abort result"):
            promote((artifact_document,), abort=True)
        self.assertEqual(self.registry.artifact_checkpoint(source), checkpoint)
        promote((artifact_document,))
        with database(self.root, control=True) as independent:
            independent.execute("BEGIN")
            self.assertEqual(artifacts.verified_incoming(independent, run), ())
            self.assertEqual(
                artifacts.verified_incoming(independent, neighbor.address.run_id), (neighbor_entry,)
            )
            self.assertEqual(artifacts.committed_head(independent, run), 2)
            self.assertEqual(artifacts.read(independent, run, f"{folder}/big", digest(big)), big)
            self.assertEqual(
                graph_documents.read(independent, artifact_document.kind, artifact_document.key),
                report_document,
            )
            self.assertEqual(
                independent.execute("SELECT count(*) FROM artifact_blobs").fetchone(), (2,)
            )

    def test_same_database_artifacts_use_only_original_rows(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        run = fixture.init()["run_id"]
        owner = Registry(fixture.root)
        source = self._artifact_source(2, run, fixture.root, owner=owner)
        item = Artifact(f".factory/memory/history/{run}/original", "attachment", b"original")
        runs = current_database().runs
        runs.store_artifact(fixture.root, run, item)
        checkpoint = owner.artifact_checkpoint(source)
        self.assertTrue(checkpoint.placement.same_file)
        window = ArtifactRange(0, 1)
        with (
            patch.object(artifacts, "original_bytes", side_effect=AssertionError("outgoing body")),
            read_only(),
            database(fixture.root, control=True) as db,
        ):
            db.execute("BEGIN")
            reply = artifacts.collect(db, run, window)
            assert isinstance(reply, ArtifactPage)
        with patch.object(artifacts, "_put_body", side_effect=AssertionError("copied body")):
            with self.assertRaisesRegex(Invalid, "Invalid body stream"):
                owner.apply_artifact_page(
                    checkpoint,
                    source,
                    window,
                    reply,
                    io.BytesIO(b"original"),
                    session=nullcontext(),
                )
            self.assertEqual(
                owner.apply_artifact_page(
                    checkpoint, source, window, reply, None, session=nullcontext()
                ),
                0,
            )
        with database(fixture.root) as independent:
            self.assertEqual(artifacts.verified_incoming(independent, run), ())
            self.assertEqual(
                artifacts.read(independent, run, item.name, digest(b"original")), b"original"
            )
            self.assertEqual(
                independent.execute("SELECT count(*) FROM artifact_blobs").fetchone(), (1,)
            )
        fixture.ledger.archive("cancelled", "Synthetic source sealed")
        with database(fixture.root) as independent:
            independent.execute("BEGIN")
            entries = artifacts.closed_entries(independent, run)
        with database(fixture.root) as db:
            db.execute("BEGIN IMMEDIATE")
            artifacts.verify_original_inventory(db, run, entries)
        with database(fixture.root) as db:
            db.execute(
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (b"corrupt!", digest(b"original")),
            )
        with self.assertRaisesRegex(Invalid, "digest mismatch"):
            owner.apply_artifact_page(
                checkpoint, source, window, reply, None, session=nullcontext()
            )

    def test_fact_commit_fences_commands_and_recovers_rollback_and_lost_reply(self) -> None:
        question = PilotQuestionView(
            id="page-question",
            text="Continue?",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=2,
            delivery="open",
        )
        run = self.submit(
            self.request(2).model_copy(
                update={
                    "resource_id": str(self.root),
                    "start_attempt_id": "c" * 32,
                    "reserved": True,
                    "prepared_at": 2.0,
                    "questions": (question,),
                    "pilot_bundle_sha256": "b" * 64,
                }
            )
        )
        source = Environment(self.root, run).fact_source(self.root)
        fact = LedgerFact(source_id=ledger_source_id(run.id, 0), kind="reserved", data={"at": 1})
        page = FactPage(start=0, head=2, facts=(fact,))
        checkpoint = self.registry.fact_checkpoint(source)
        rival = Registry(self.root)
        before = saved_facts(rival, run.id)
        guarded_cursors: list[str] = []

        current_generation = 2

        @contextmanager
        def owner_session(generation: int) -> Iterator[None]:
            if generation != current_generation:
                raise StaleCheckpoint("Observer generation changed")
            yield None
            rows = saved_facts(rival, run.id, before[-1][0])
            self.assertEqual(len(rows), 1, "Ledger page must commit before the session guard exits")
            ((cursor, stored),) = rows
            self.assertEqual(stored.model_dump(), fact.model_dump())
            self.assertEqual(rival.fact_checkpoint(source).next_fact, page.end)
            guarded_cursors.append(cursor)

        with self.assertRaisesRegex(StaleCheckpoint, "generation changed"):
            rival.apply_fact_page(checkpoint, source, page, session=owner_session(1))

        def interrupted_write(*_args: object) -> None:
            self.assertEqual(saved_facts(rival, run.id), before)
            raise OSError("interrupted before position write")

        with (
            patch(
                "factory.database.sqlite.isolated_run_registry._advance_fact",
                side_effect=interrupted_write,
            ),
            self.assertRaisesRegex(OSError, "interrupted before position write"),
        ):
            self.registry.apply_fact_page(checkpoint, source, page, session=nullcontext())
        self.assertEqual(rival.fact_checkpoint(source), checkpoint)
        self.assertEqual(saved_facts(rival, run.id), before)
        committed = self.registry.apply_fact_page(
            checkpoint, source, page, session=owner_session(current_generation)
        )
        self.assertEqual(tuple(guarded_cursors), committed.cursors)
        with self.assertRaisesRegex(StaleCheckpoint, "checkpoint changed"):
            rival.apply_fact_page(checkpoint, source, page, session=nullcontext())
        reopened = Registry(self.root)
        after = reopened.fact_checkpoint(source)
        self.assertEqual(after.next_fact, 1)
        self.assertEqual(len(saved_facts(reopened, run.id)), len(before) + 1)
        replay = reopened.apply_fact_page(after, source, page, session=nullcontext())
        self.assertTrue(replay.duplicate)
        self.assertEqual(replay.cursors, committed.cursors)
        self.assertEqual(reopened.fact_checkpoint(source), after)

        mismatches: tuple[dict[str, object], ...] = (
            {"at": 1.0},
            {"at": 1, "node": None},
            {"at": 2},
        )
        assert RunUpdate(source_id=fact.source_id, kind=fact.kind, data=mismatches[0]) == RunUpdate(
            source_id=fact.source_id, kind=fact.kind, data=fact.data
        )
        for data in mismatches:
            changed = LedgerFact(source_id=fact.source_id, kind=fact.kind, data=data)
            with self.assertRaisesRegex(Invalid, "different content"):
                reopened.apply_fact_page(
                    after,
                    source,
                    FactPage(start=0, head=2, facts=(changed,)),
                    session=nullcontext(),
                )
        for malformed, message in (
            (FactPage(start=2, head=2, facts=()), "gap or overlapping"),
            (FactPage(start=0, head=0, facts=()), "head regressed"),
            (FactPage(start=1, head=2, facts=(fact,)), "source index"),
            (FactPage(start=0, head=2, facts=(fact, fact)), "gap or overlapping"),
        ):
            with self.assertRaisesRegex(Invalid, message):
                reopened.apply_fact_page(after, source, malformed, session=nullcontext())
        for changed_source in (
            source.model_copy(update={"generation": "d" * 64}),
            source.model_copy(update={"resource_id": "different-resource"}),
            source.model_copy(update={"start_attempt_id": "d" * 32}),
            source.model_copy(update={"address": RunAddress(factory_id="foreign", run_id=run.id)}),
        ):
            with self.assertRaisesRegex(Invalid, "another Runtime binding"):
                reopened.apply_fact_page(after, changed_source, page, session=nullcontext())
        for update in (fact, RunUpdate(source_id="external", kind="checkpoint", data={})):
            with self.assertRaisesRegex(Invalid, "Reserved observation"):
                reopened.publish_fact(run.id, update)
        self.assertEqual(reopened.fact_checkpoint(source), after)

        # Real Control commands can commit while a previously read Ledger page waits.
        reopened.record_answer(run.id, question.id, "private-answer", False)
        with self.assertRaisesRegex(StaleCheckpoint, "checkpoint changed"):
            reopened.apply_fact_page(after, source, page, session=nullcontext())
        after_answer = reopened.fact_checkpoint(source)
        reopened.stop(run.id, "stop after answer")
        with self.assertRaisesRegex(StaleCheckpoint, "checkpoint changed"):
            reopened.apply_fact_page(after_answer, source, page, session=nullcontext())
        stopped = reopened.fact_checkpoint(source)
        with self.assertRaisesRegex(Invalid, "stopped or terminal"):
            reopened.apply_fact_page(stopped, source, page, session=nullcontext())
        tail = LedgerFact(source_id=ledger_source_id(run.id, 1), kind="archived", data={"at": 2})
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = fact.model_copy(update={"data": {"at": 1.0}})
            with self.assertRaisesRegex(Invalid, "different content"):
                append_final_facts(db, stopped, source, [changed, tail])
            with self.assertRaisesRegex(Invalid, "shorter"):
                append_final_facts(db, stopped, source, [])
            self.assertEqual(append_final_facts(db, stopped, source, [fact, tail]), 2)
        rows = saved_facts(reopened, run.id, committed.cursors[0])
        self.assertEqual(rows[-1][1].model_dump(), tail.model_dump())
        self.assertNotIn("private-answer", str(rows))
        self.assertEqual(reopened.fact_checkpoint(source).next_fact, 2)

    def test_mixed_observations_leave_449_rows_after_source_fact_64(self) -> None:
        run = self.submit(
            self.request(2).model_copy(
                update={"resource_id": str(self.root), "reserved": True, "prepared_at": 2.0}
            )
        )
        source = Environment(self.root, run).fact_source(self.root)
        facts = tuple(
            LedgerFact(source_id=ledger_source_id(run.id, index), kind="poll", data={"at": index})
            for index in range(512)
        )
        cursor = ""
        for start in range(0, len(facts), 64):
            current = self.registry.fact_checkpoint(source)
            page = FactPage(start=start, head=512, facts=facts[start : start + 64])
            committed = self.registry.apply_fact_page(current, source, page, session=nullcontext())
            self.assertEqual(committed.next_fact, start + 64)
            self.assertEqual(len(committed.cursors), 64)
            if start == 0:
                cursor = committed.cursors[-1]
                self.registry.change(
                    run.id, lambda run: run.model_copy(update={"reason": "control recorded"})
                )
        rows = saved_facts(Registry(self.root), run.id, cursor)
        self.assertEqual(len(rows), 449)
        self.assertEqual(rows[0][1].kind, "checkpoint")
        self.assertEqual(
            [fact.model_dump() for _, fact in rows[1:]],
            [fact.model_dump() for fact in facts[64:]],
        )
        snapshot = self.registry.fact_checkpoint(source)
        self.registry.change(run.id, lambda run: run.model_copy(update={"reserved": False}))
        with self.assertRaisesRegex(StaleCheckpoint, "binding changed"):
            self.registry.apply_fact_page(
                snapshot, source, FactPage(start=512, head=512, facts=()), session=nullcontext()
            )

    def test_managed_sandbox_ignores_qualification_fixture_environment(self) -> None:
        project_id = self.registry.project_id(create=True)
        target = HostTarget(name="fixture", origin="https://127.0.0.1:8443", key_env="FIXTURE_KEY")
        run = self.request(1).model_copy(
            update={
                "target": target,
                "pilot_bundle_sha256": "a" * 64,
                "image": "example.invalid/test",
            }
        )
        with (
            patch.dict(os.environ, {"FACTORY_TEST_OPENSANDBOX_GROUPS_ROOT": "/not-a-stand"}),
            patch("factory.isolated_runs.environment.connection_material"),
            patch("factory.isolated_runs.environment.sandbox_adapter") as adapter,
        ):
            environment = Environment(self.root, run)
            self.assertIsNone(environment.sandbox_qualification)
            environment.create()
        self.assertIsNotNone(project_id)
        adapter.return_value.create.assert_called_once_with(run.id, run.image)
        adapter.return_value.create_qualified.assert_not_called()

    def test_sandbox_login_lease_is_bound_without_reading_login_contents(self) -> None:
        root = self.root.resolve()
        checkout, lease = root / "fixture", root / "lease"
        checkout.mkdir()
        lease.mkdir(mode=0o700)
        login = lease / "login"
        login.mkdir(mode=0o700)
        auth = login / "auth.json"
        auth.touch(mode=0o600)
        auth.write_bytes(b"inert fixture")
        graph: LockedGraph = {
            "nodes": [],
            "tasks": {},
            "agents": {},
            "sources": {},
            "after_archive": "teacher",
        }
        proposal = "a" * 64
        image_id = "sha256:" + "d" * 64
        profile = SandboxQualificationProfile(
            exchange_root=str(root), image=image_id, image_id=image_id, codex_lease=str(lease)
        )
        target = HostTarget(
            name="fixture",
            origin="https://127.0.0.1:8443",
            key_env="FIXTURE_API_KEY",
            ca_path="ca.pem",
            egress_targets=("chatgpt.com",),
            qualification=profile,
        )
        run = self.request(1).model_copy(
            update={
                "request": Request(key="fixture-one", task=proposal, host=target.name),
                "target": target,
                "collection": CollectionGrant(allowed=False, policy_sha256="b" * 64),
                "intake": FrozenIntake(
                    proposal_id=proposal,
                    graph=graph,
                    graph_sha256=graph_identity(graph),
                    policy_sha256="b" * 64,
                    source_files={},
                ),
                "image": image_id,
                "reserved": True,
                "create_intent": "c" * 32,
                "start_attempt_id": "c" * 32,
            }
        )
        atomic_json(
            lease / "authorization.json",
            {
                "checkout": str(checkout),
                "key": "fixture-one",
                "proposal": proposal,
                "base": BASE,
                "image_id": image_id,
            },
        )
        stand = SandboxQualification(checkout, target, profile)
        read_bytes = Path.read_bytes

        def read(path: Path) -> bytes:
            self.assertNotEqual(path, auth)
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read):
            adapter = OpenSandboxAdapter(
                endpoint=target.origin,
                api_key="inert",
                tls=ssl.create_default_context(),
                project_id="f" * 32,
                egress_targets=target.egress_targets,
            )
            self.assert_qualification_image_timeout_blocks_create(run, stand, adapter)
            # Exercise the actual qualification gate with no Docker daemon or live credentials.
            with (
                patch(
                    "factory.isolated_runs.sandbox_qualification._dedicated_docker",
                    return_value=True,
                ) as dedicated_docker,
                patch.object(DockerAdapter, "_image_id", return_value=None) as inspect,
                patch.object(adapter, "_create") as create,
            ):
                with self.assertRaises(OpenSandboxAccessError):
                    adapter.create_qualified(run, stand)
                self.assertFalse((lease / "claimed.json").exists())
                create.assert_not_called()
                inspect.assert_called_once_with(image_id)
                tagged = profile.model_copy(update={"image": "fixture:mutable"})
                tagged_target = target.model_copy(update={"qualification": tagged})
                tagged_run = run.model_copy(update={"target": tagged_target, "image": tagged.image})
                with self.assertRaises(OpenSandboxAccessError):
                    adapter.create_qualified(
                        tagged_run, SandboxQualification(checkout, tagged_target, tagged)
                    )
                create.assert_not_called()
                inspect.assert_called_once_with(image_id)
                inspect.return_value = image_id
                dedicated_docker.return_value = False
                with self.assertRaises(OpenSandboxAccessError):
                    adapter.create_qualified(run, stand)
                self.assertFalse((lease / "claimed.json").exists())
                create.assert_not_called()
                dedicated_docker.return_value = True
                adapter.create_qualified(run, stand)
                self.assertEqual(create.call_args.args[:2], (run.id, image_id))
                volumes = create.call_args.args[2]["volumes"]
                self.assertEqual(volumes[1].host.path, str(login))
                self.assertTrue(volumes[1].read_only)
            self.assertEqual(stand.login_directory(run, claim=True), login)
            self.assertEqual(stand.login_directory(run), login)
            changed = run.model_copy(
                update={"start_attempt_id": "e" * 32, "create_intent": "e" * 32}
            )
            with self.assertRaisesRegex(ValueError, "receipt conflicts"):
                stand.login_directory(changed, claim=True)
            other = run.model_copy(update={"request": Request(key="not-authorized", task=proposal)})
            with self.assertRaisesRegex(ValueError, "differs from the approved run"):
                stand.login_directory(other, claim=True)
            auth.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "file is not protected"):
                stand.login_directory(run)

    def assert_qualification_image_timeout_blocks_create(
        self, run: Run, stand: SandboxQualification, adapter: OpenSandboxAdapter
    ) -> None:
        host = Host(stand.checkout)
        queued = run.model_copy(
            update={"reserved": False, "create_intent": None, "start_attempt_id": None}
        )
        host.registry.submit(queued.request, queued.config_path, lambda: queued)
        host.registry.admit(lambda _: 1, {stand.target.connection: Reachability()})
        admitted = host.registry.get(run.id)
        self.assertTrue(admitted.reserved)

        def timeout_inspection(*_args: object, **_kwargs: object) -> None:
            self.assertIsNotNone(host.registry.get(run.id).create_intent)
            raise subprocess.TimeoutExpired("private fixture command", 10)

        with (
            patch("factory.isolated_runs.environment.connection_material"),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch(
                "factory.isolated_runs.sandbox_qualification._dedicated_docker", return_value=True
            ),
            patch.object(adapter, "probe"),
            patch.object(adapter, "_create") as create,
            patch.object(SandboxQualification, "login_directory", autospec=True) as login,
            patch.object(SandboxQualification, "exchange", autospec=True) as exchange,
            patch(
                "factory.isolated_runs.docker.subprocess",
                wraps=subprocess,
                TimeoutExpired=subprocess.TimeoutExpired,
            ) as docker_commands,
        ):
            inspect = docker_commands.run
            inspect.side_effect = timeout_inspection
            _, resource = host.create_sandbox(admitted, Environment(stand.checkout, admitted))
        inspect.assert_called_once()
        timeout = inspect.call_args.kwargs["timeout"]
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 10)
        login.assert_not_called()
        exchange.assert_not_called()
        create.assert_not_called()
        self.assertIsNone(resource)
        settled = host.registry.get(run.id)
        self.assertIsNone(settled.create_intent)
        self.assertFalse(settled.reserved)
        self.assertTrue(settled.admission_blocked)
        self.assertEqual(settled.reason, "OpenSandbox qualification was rejected")

    def process(
        self, *args: str, working: Path, control: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, "PYTHONPATH": str(FACTORY_ROOT / "tooling")}
        environment.pop(CONTROL, None)
        if control is not None:
            environment[CONTROL] = str(control)
        return subprocess.run(
            [sys.executable, *args],
            cwd=working,
            env=environment,
            text=True,
            capture_output=True,
            check=check,
            timeout=30,
        )

    def test_worktree_grant_replay_keeps_the_slot_until_exact_cessation(self) -> None:
        checksum = "a" * 64
        worktree = self.root / "worktree"
        worktree.mkdir()
        control = self.root / "receiver-address"
        leases = control / "leases"
        leases.mkdir(parents=True)
        run = self.submit(
            self.request(2).model_copy(
                update={
                    "resource_id": str(worktree),
                    "start_attempt_id": "b" * 32,
                    "pilot_bundle_sha256": checksum,
                }
            )
        )
        competitor = self.submit(self.request(4))
        self.registry.admit(lambda _: 2)
        factory_id = self.registry.project_id()
        assert factory_id is not None and run.start_attempt_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(worktree),
            start_attempt_id=run.start_attempt_id,
        )
        atomic_json(
            control / "start.json",
            Binding(
                run_id=run.id,
                mode="worktree",
                workspace=str(worktree),
                task="factory-pilot:sha256:" + checksum,
                config_path=run.config_path,
                pilot_bundle_sha256=checksum,
                worker_scope=scope,
            ).model_dump(mode="json"),
        )
        lease = Lease(run_id=run.id, dispatch="c" * 32, pool="fixture")
        ticket = worker_ticket(scope, lease)
        atomic_json(leases / f"{lease.dispatch}.request", lease.model_dump(mode="json"))
        self.process(
            "-c",
            "import sys; from pathlib import Path; "
            "from factory.contracts.admission import WorkerTicket; "
            "from factory.database.sqlite.isolated_run_registry import Registry; "
            "assert Registry(Path(sys.argv[1])).request_worker_slot("
            "WorkerTicket.model_validate_json(sys.argv[2]), 1)",
            str(self.root),
            ticket.model_dump_json(),
            working=self.root,
        )
        receive = ("-m", "factory.isolated_runs.receiver", "worktree-grant", str(control))
        self.process(*receive, ticket.model_dump_json(), working=worktree)
        resumed = Registry(self.root)
        self.assertTrue(resumed.request_worker_slot(ticket, 1))
        path = leases / f"{lease.dispatch}.granted"
        timestamp = path.stat().st_mtime_ns
        reply = self.process(*receive, ticket.model_dump_json(), working=worktree)
        self.assertEqual(ticket, WorkerTicket.model_validate_json(reply.stdout))
        self.assertEqual(timestamp, path.stat().st_mtime_ns)
        with database(self.root) as db:
            self.assertEqual(
                [(lease.dispatch, "granted")],
                db.execute("SELECT dispatch_id,status FROM worker_requests").fetchall(),
            )
        for changed in (
            ticket.model_copy(update={"pool": "other"}),
            ticket.model_copy(
                update={"scope": scope.model_copy(update={"start_attempt_id": "e" * 32})}
            ),
        ):
            with self.assertRaises(Invalid):
                resumed.request_worker_slot(changed, 1)
            self.assertNotEqual(
                0,
                self.process(
                    *receive, changed.model_dump_json(), working=worktree, check=False
                ).returncode,
            )
        observed = WorkerBinding(node_id="writer", handle=f"{run.id}-writer-e0", generation=0)
        resumed.confirm_worker_binding(ticket, observed)
        resumed.confirm_worker_binding(ticket, observed)
        with self.assertRaisesRegex(Invalid, "binding changed"):
            resumed.confirm_worker_binding(ticket, observed.model_copy(update={"generation": 1}))
        unknown = WorkerEvidence(ticket=ticket, status="unknown", binding=observed)
        self.assertEqual(unknown, resumed.reconcile_worker(unknown))
        with self.assertRaisesRegex(Invalid, "cessation evidence"):
            resumed.release_worker_slot(unknown)
        waiting = Lease(run_id=competitor.id, dispatch="d" * 32, pool=lease.pool)
        self.assertFalse(resumed.worker_lease(waiting, 1))
        stopped = WorkerEvidence(
            ticket=ticket,
            status="effects_stopped",
            binding=observed,
            operation_key="f" * 64,
            proof_id="exact fixture proof",
        )
        self.assertEqual(stopped, resumed.reconcile_worker(stopped))
        resumed.release_worker_slot(stopped)
        resumed.release_worker_slot(stopped)
        self.assertTrue(resumed.worker_lease(waiting, 1))

    def test_delayed_stop_and_accept_converge_across_independent_stores(self) -> None:
        for accept_first in (False, True):
            with self.subTest(accept_first=accept_first):
                f = WorkflowFixture(self.addCleanup, programmatic=True)
                f.init()
                control = Path(self.enterContext(tempfile.TemporaryDirectory()))
                run_id = f.ledger.read()["run_id"]
                run = self.submit(
                    self.request(6 if accept_first else 8).model_copy(update={"id": run_id})
                )
                self.registry.admit(lambda _: 2)
                run = self.registry.change(
                    run.id, lambda current: current.transition("ready", prepared_at=12.0)
                )
                self.registry.change(run.id, lambda current: current.transition("started"))
                atomic_json(
                    control / "start.json",
                    Binding(
                        run_id=run_id,
                        mode="worktree",
                        workspace=str(f.root),
                        task="fixture",
                        config_path=f.config["_path"],
                    ).model_dump(mode="json"),
                )
                # Archive rechecks command evidence in a child with this environment.
                with patch.dict(
                    os.environ, {CONTROL: str(control), "PYTHONPATH": str(FACTORY_ROOT / "tooling")}
                ):
                    f.complete()
                self.process(
                    "-c",
                    "import sys; from pathlib import Path; "
                    "from factory.database.sqlite.isolated_run_registry import Registry; "
                    "Registry(Path(sys.argv[1])).stop(sys.argv[2], 'owner fixture stop')",
                    str(self.root),
                    run_id,
                    working=self.root,
                )
                registry = Registry(self.root)
                self.assertEqual("owner fixture stop", registry.get(run_id).stop_reason)
                self.assertFalse((control / "stop.json").exists())
                git_env = {
                    **os.environ,
                    "GIT_AUTHOR_NAME": "Fixture",
                    "GIT_AUTHOR_EMAIL": "fixture@example.com",
                    "GIT_COMMITTER_NAME": "Fixture",
                    "GIT_COMMITTER_EMAIL": "fixture@example.com",
                }
                for args in (
                    ("init", "-q"),
                    ("add", "lib", "AGENTS.md", "fixture-project.yaml"),
                    ("commit", "-qm", "fixture"),
                ):
                    subprocess.run(
                        ["git", *args], cwd=f.root, env=git_env, check=True, capture_output=True
                    )
                (f.root / ".git/info/exclude").write_text(".factory/\n", encoding="utf-8")
                complete = (
                    "-c",
                    "import sys; from factory.runtime.workflow import Ledger; "
                    "Ledger(sys.argv[1]).archive('completed', 'fixture accepted')",
                    str(f.root),
                )
                if accept_first:
                    self.process(*complete, working=f.root, control=control)
                reply = self.process(
                    "-m",
                    "factory.isolated_runs.receiver",
                    "stop",
                    str(control),
                    "owner fixture stop",
                    working=f.root,
                )
                observed = Observation.model_validate_json(reply.stdout)
                run = registry.change(run_id, lambda current: current.transition("stop"))
                saved = Host(self.root).apply_view(run, observed)

                def settle(current: Run, result: Result | None = observed.result) -> Run:
                    return current.transition("settled", result=result)

                saved = registry.apply(saved, settle)
                expected = "completed" if accept_first else "cancelled"
                assert saved.result is not None
                self.assertEqual(expected, saved.result.outcome)
                self.assertEqual(not accept_first, saved.stop_applied)
                repeated = self.process(
                    "-m",
                    "factory.isolated_runs.receiver",
                    "stop",
                    str(control),
                    "owner fixture stop",
                    working=f.root,
                )
                self.assertEqual(
                    observed.result, Observation.model_validate_json(repeated.stdout).result
                )
                if not accept_first:
                    late = self.process(*complete, working=f.root, control=control, check=False)
                    self.assertNotEqual(0, late.returncode)
                    self.assertIn("Stop was recorded", late.stderr)
                self.assertEqual(int(accept_first), len(teacher.pending(f.root)))

    @unittest.skipUnless(sys.platform == "linux", "Linux supervisor required")
    def test_owner_stop_recovers_failed_unbound_create_and_releases_worker_slot(self) -> None:
        from factory.adapters.acpx_adapter import install_connection, run_operation
        from factory.control.admission import observe_worker
        from factory.environment import settings, use_environment
        from factory.isolated_runs import receiver_lifecycle
        from factory.runtime.implement_runtime import AcpxCessationObserver, drive_pilot_attempt

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        (f.root / "lib").chmod(0o755)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "a" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        f.claim("write-label")
        transport = MagicMock(return_value=subprocess.CompletedProcess([], 1))
        run_operation(f.ledger, "write-label", "create", run=transport)
        drive_pilot_attempt(f.ledger, "write-label", run=transport)
        transport.assert_called_once()
        state = f.ledger.read()
        dispatch = state["nodes"]["write-label"]["dispatch_id"]
        self.assertEqual("unknown", state["nodes"]["write-label"]["status"])
        run = self.submit(
            self.request(2).model_copy(
                update={
                    "id": state["run_id"],
                    "resource_id": str(f.root),
                    "pilot_bundle_sha256": checksum,
                    "start_attempt_id": "b" * 32,
                }
            )
        )
        self.registry.admit(lambda _: 2)
        factory_id = self.registry.project_id()
        assert factory_id is not None and run.start_attempt_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(f.root),
            start_attempt_id=run.start_attempt_id,
        )
        control = self.root / "receiver-address"
        (control / "leases").mkdir(parents=True)
        binding = Binding(
            run_id=run.id,
            mode="worktree",
            workspace=str(f.root),
            task="factory-pilot:sha256:" + checksum,
            config_path=run.config_path,
            pilot_bundle_sha256=checksum,
            worker_scope=scope,
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        atomic_json(control / "receiver.exited", {"exit_code": 1})
        lease = Lease(run_id=run.id, dispatch=dispatch, pool="fixture")
        ticket = worker_ticket(scope, lease)
        self.assertTrue(self.registry.request_worker_slot(ticket, 1))
        for suffix in ("request", "granted"):
            atomic_json(control / "leases" / f"{dispatch}.{suffix}", lease.model_dump())
        owner_reason = "owner stopped failed create"
        run = self.registry.stop(run.id, owner_reason)
        request = next(event for event in state["events"] if event.get("operation") == "create")
        address = {
            "run_id": run.id,
            "node_id": "write-label",
            "dispatch_id": dispatch,
            "operation_key": request["operation_key"],
            "generation": 0,
            "handle": request["session"],
        }
        proof = "d" * 64
        env = {
            **settings(),
            "FACTORY_LINUX_SUPERVISOR_SOCKET": str(control / "supervisor.sock"),
            "FACTORY_LINUX_SUPERVISOR_UID": "0",
        }
        environment = MagicMock(directory=control)
        environment.reconcile.return_value = f.root
        environment.cessation_observer.return_value = AcpxCessationObserver(stop=True)
        with (
            use_environment(env),
            patch("factory.isolated_runs.diagnostics.Environment", return_value=environment),
            patch("factory.isolated_runs.linux_supervisor.supervisor_request") as supervisor,
        ):
            supervisor.side_effect = [ValueError("Foreign or missing protected receipt")]
            pending = receiver_lifecycle.stop(control, owner_reason, scope=scope)
            self.assertIsNone(pending.result)
            (unknown,) = pending.worker_evidence
            self.assertEqual("unknown", unknown.status)
            observe_worker(self.registry, unknown)
            with database(self.root) as db:
                self.assertEqual(
                    [("granted",)], db.execute("SELECT status FROM worker_requests").fetchall()
                )

            supervisor.side_effect = [{"proof_id": proof}, ValueError("Release unconfirmed")]
            self.assertIsNone(receiver_lifecycle.stop(control, owner_reason, scope=scope).result)
            self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])

            supervisor.reset_mock()
            supervisor.side_effect = [{"proof_id": proof}, {"released": True}]
            recover_run(self.root, self.registry, run)
            terminal = receiver_lifecycle.stop(control, owner_reason, scope=scope)
            self.assertEqual(terminal, receiver_lifecycle.stop(control, owner_reason, scope=scope))
            self.assertEqual(
                [{"action": action, "attempt": address} for action in ("stop", "release")],
                [call.args[2] for call in supervisor.call_args_list],
            )
        assert terminal.result is not None
        self.assertEqual("cancelled", terminal.result.outcome)
        (evidence,) = terminal.worker_evidence
        self.assertEqual("effects_stopped", evidence.status)
        self.assertIsNone(evidence.binding)
        self.assertEqual(proof, evidence.proof_id)
        for _ in range(2):
            observe_worker(self.registry, evidence)
        with database(self.root) as db:
            self.assertEqual(
                [("released",)], db.execute("SELECT status FROM worker_requests").fetchall()
            )
        final = f.ledger.read()
        self.assertIsNone(final["nodes"]["write-label"].get("handle"))
        self.assertEqual(
            ["create"],
            [
                event["operation"]
                for event in final["events"]
                if event["event"] == "transport_requested"
            ],
        )
        self.assertEqual(
            1, sum(event["event"] == "pilot_worker_stopped" for event in final["events"])
        )

    def test_stop_proves_a_granted_worker_with_no_transport_intent_was_never_created(self) -> None:
        from factory.control.admission import observe_worker
        from factory.isolated_runs import receiver_lifecycle

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        checksum = "a" * 64
        ledger = f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        f.claim("write-label")
        dispatch = f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        run = self.submit(
            self.request(2).model_copy(
                update={
                    "id": ledger["run_id"],
                    "resource_id": str(f.root),
                    "pilot_bundle_sha256": checksum,
                    "start_attempt_id": "b" * 32,
                }
            )
        )
        self.registry.admit(lambda _: 2)
        factory_id = self.registry.project_id()
        assert factory_id is not None and run.start_attempt_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(f.root),
            start_attempt_id=run.start_attempt_id,
        )
        control = self.root / "receiver"
        (control / "leases").mkdir(parents=True)
        binding = Binding(
            run_id=run.id,
            mode="worktree",
            workspace=str(f.root),
            task="factory-pilot:sha256:" + checksum,
            config_path=run.config_path,
            pilot_bundle_sha256=checksum,
            worker_scope=scope,
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        atomic_json(control / "receiver.exited", {"exit_code": 1})
        lease = Lease(run_id=run.id, dispatch=dispatch, pool="fixture")
        ticket = worker_ticket(scope, lease)
        self.assertTrue(self.registry.request_worker_slot(ticket, 1))
        for suffix in ("request", "granted"):
            atomic_json(control / "leases" / f"{dispatch}.{suffix}", lease.model_dump())
        reason = "Stop after pretransport failure"
        self.registry.stop(run.id, reason)
        with patch("factory.isolated_runs.linux_supervisor.supervisor_request") as supervisor:
            observed = receiver_lifecycle.stop(control, reason, scope=scope)
        supervisor.assert_not_called()
        assert observed.result is not None
        self.assertEqual(observed.result.outcome, "cancelled")
        (evidence,) = observed.worker_evidence
        self.assertEqual(evidence.status, "not_created")
        observe_worker(self.registry, evidence)
        with database(self.root) as db:
            self.assertEqual(
                db.execute("SELECT status FROM worker_requests").fetchone(), ("released",)
            )

    def test_receiver_uses_the_bound_worktree_review_database(self) -> None:
        from dataclasses import asdict

        from factory.contracts.admission import WorkerConfirmation
        from factory.database.sqlite.review_db import DATABASE as REVIEW_DATABASE
        from factory.environment import settings, use_environment
        from factory.review.review_run import ManagedReviewJob

        workflow = WorkflowFixture(self.addCleanup, programmatic=True)
        root = workflow.root.resolve()
        controller = self.root / "controller"
        controller.mkdir()
        for args in (
            ("init", "-q"),
            (
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.com",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            ),
        ):
            subprocess.run(["git", *args], cwd=controller, check=True, capture_output=True)
        staged = self.root / "fixture-inputs"
        root.rename(staged)
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(root)],
            cwd=controller,
            check=True,
            capture_output=True,
        )
        for child in staged.iterdir():
            child.rename(root / child.name)

        checksum = "a" * 64
        state = workflow.ledger.init(workflow.g, workflow.config, pilot_bundle_sha256=checksum)
        run_id = state["run_id"]
        control = self.root / "receiver-address"
        leases = control / "leases"
        leases.mkdir(parents=True)
        scope = WorkerScope(
            address=RunAddress(factory_id="b" * 64, run_id=run_id),
            resource_id=str(root),
            start_attempt_id="c" * 32,
        )
        binding = Binding(
            run_id=run_id,
            workspace=str(root),
            config_path=".factory/factory.yaml",
            mode="worktree",
            task="factory-pilot:sha256:" + checksum,
            pilot_bundle_sha256=checksum,
            worker_scope=scope,
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        review_id = "code-review-" + "d" * 28
        job = ManagedReviewJob(run_id, review_id, "e" * 64, "reviewer", "f" * 32, "reviewer", 0)
        lease = Lease(run_id=run_id, dispatch=job.dispatch, pool="fixture", review_id=review_id)
        for suffix in ("request", "granted"):
            atomic_json(leases / f"{job.dispatch}.{suffix}", lease.model_dump())
        with workflow.ledger.locked():
            workflow.ledger.save(state, "review_linked", node="write-label", handoff=review_id)
        attempt = Attempt(
            role=job.role,
            node=job.node,
            dispatch=job.dispatch,
            number=1,
            status="running",
            handle=job.handle,
            evidence=[{"managed_review": asdict(job)}],
        )
        process = ProcessRun(
            run_id=review_id,
            process="code-review",
            subject={"manifest": {"snapshot_id": job.snapshot_id}},
            definitions={},
            handlers={},
            state=ProcessState(phase="review", attempts={job.node: [attempt]}),
            revision=0,
        )
        with use_environment({**settings(), CONTROL: str(control)}):
            repository = current_database().processes
            review = repository.create(root, process)
        self.assertTrue((root / REVIEW_DATABASE).is_file())
        self.assertFalse((controller / REVIEW_DATABASE).exists())

        confirmation = WorkerConfirmation(
            ticket=worker_ticket(scope, lease),
            binding=WorkerBinding(node_id=job.node, handle=job.handle, generation=job.generation),
        )

        def invoke(action: str, *details: str) -> str:
            return self.process(
                "-m", "factory.isolated_runs.receiver", action, str(control), *details, working=root
            ).stdout

        waiting = Observation.model_validate_json(invoke("observe"))
        self.assertEqual([job.dispatch], waiting.worker_confirmations_pending)
        confirmed = invoke("worktree-confirm", confirmation.model_dump_json())
        self.assertEqual(confirmation, WorkerConfirmation.model_validate_json(confirmed))
        self.assertEqual(
            [], Observation.model_validate_json(invoke("observe")).worker_confirmations_pending
        )

        with use_environment({**settings(), CONTROL: str(control)}):
            saved = review.state.attempts[job.node][0]
            saved.status = "done"
            saved.evidence.append(
                {"managed_sealed": {"operation_key": job.operation("prompt"), "proof_id": "7" * 64}}
            )
            repository.save(root, review, "fixture-sealed", "seal", "finished", {})

        stop_details = ("stop linked Review fixture", scope.model_dump_json())
        stopped = Observation.model_validate_json(invoke("stop", *stop_details))
        self.assertEqual(stopped, Observation.model_validate_json(invoke("stop", *stop_details)))
        assert stopped.result is not None
        self.assertEqual("cancelled", stopped.result.outcome)
        (evidence,) = stopped.worker_evidence
        self.assertEqual(
            ("effects_stopped", confirmation.binding), (evidence.status, evidence.binding)
        )
        self.assertTrue(stopped.stop_applied)
        self.assertFalse((controller / REVIEW_DATABASE).exists())

    def remote(self, number: int, target: HostTarget) -> Run:
        run = self.request(number)
        return self.submit(
            run.model_copy(
                update={
                    "request": run.request.model_copy(update={"host": target.name}),
                    "mode": "container",
                    "target": target,
                    "image": "fixture:one",
                }
            )
        )

    def test_sandbox_qualification_is_pinned_by_the_host_registry(self) -> None:
        factory = self.root / ".factory"
        factory.mkdir(exist_ok=True)
        hosts = factory / "hosts.local.yaml"
        profile = SandboxQualificationProfile(
            exchange_root="/fixture/exchange", image="fixture:one", image_id="sha256:" + "d" * 64
        )
        entry: dict[str, object] = {
            "provider": "opensandbox",
            "endpoint": "https://127.0.0.1:8443",
            "api_key_env": "FIXTURE_SANDBOX_KEY",
            "ca_file": "ca.pem",
            "qualification": profile.model_dump(),
        }
        hosts.write_text(yaml.safe_dump({"hosts": {"fixture": entry}}), encoding="utf-8")
        target = select_host(self.root, "fixture")
        self.assertEqual(target.qualification, profile)
        run = self.remote(1, target)

        entry["endpoint"] = "https://outside.example.invalid"
        hosts.write_text(yaml.safe_dump({"hosts": {"fixture": entry}}), encoding="utf-8")
        with self.assertRaisesRegex(Invalid, "requires the dedicated local HTTPS server"):
            select_host(self.root, "fixture")
        self.assertEqual(self.registry.get(run.id).target, target)
        self.assertNotIn("qualification", run.public(detail=True))

    def test_managed_sandbox_connects_worker_groups_before_preparation(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        queued = self.remote(1, target)
        resource = SandboxResource(id="fixture-1", run_id=queued.id, image="fixture:one")
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        run = self.registry.change(
            queued.id,
            lambda current: current.model_copy(
                update={"resource_id": resource.id, "pilot_bundle_sha256": "b" * 64}
            ),
        )
        environment = create_autospec(Environment, instance=True)
        environment.managed = True
        observed: list[str] = []
        environment.prepare.side_effect = lambda *args, **kwargs: observed.append("prepared")
        host = Host(self.root)
        with (
            patch("factory.isolated_runs.host.Environment", return_value=environment),
            patch.object(
                host, "connect_sandbox_groups", side_effect=lambda *args: observed.append("groups")
            ) as connect,
        ):
            host.prepare_sandbox(run, environment, resource)
        self.assertEqual(observed, ["groups", "prepared"])
        attempt, selected, attached = connect.call_args.args
        self.assertIsNotNone(attempt.start_attempt_id)
        self.assertIs(selected, environment)
        self.assertEqual(attached, resource)
        self.assertEqual(self.registry.get(run.id).operation, "startup")

    def test_remote_cleanup_reconciles_acknowledgement_and_interrupted_delete(self) -> None:
        for number, response_lost in enumerate((True, False), start=1):
            with self.subTest(response_lost=response_lost):
                self._check_remote_cleanup(number, response_lost=response_lost)

    def _check_remote_cleanup(self, number: int, *, response_lost: bool) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(number, target)
        resource = SandboxResource(id=f"fixture-{number}", run_id=run.id, image="fixture:one")
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        terminal = self.registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "stage": "archive",
                    "resource_id": resource.id,
                    "result": Result(outcome="cancelled", reason="fixture stop"),
                }
            ),
        )
        receipt = accept_result(self.root, terminal, None, None, None)
        cleaning = self.registry.get(run.id)
        self.assertEqual(cleaning.result_id, receipt.result_id)
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource
        adapter.find.return_value = []

        def delete(current: SandboxResource) -> None:
            self.assertEqual(current, resource)
            pending = Registry(self.root).get(run.id)
            self.assertTrue(pending.cleanup_requested and pending.delete_requested)
            self.assertFalse(pending.delete_acknowledged)
            if response_lost:
                raise OpenSandboxUnavailable("Interrupted DELETE")

        adapter.remove.side_effect = delete
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            wrong_receipt = cleaning.model_copy(update={"result_id": "f" * 64})
            Host(self.root).tick(wrong_receipt, 0)
            adapter.inspect.assert_not_called()
            adapter.remove.assert_not_called()
            self.assertFalse(self.registry.get(run.id).delete_requested)
            with database(self.root) as db:
                db.execute(
                    "INSERT INTO run_answer_commands VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        run.id,
                        "fixture-question",
                        f"fixture-{number}",
                        "d" * 32,
                        1,
                        "yes",
                        0,
                        "recorded",
                        None,
                    ),
                )
            [recorded] = self.registry.pending_answers(run.id)
            Host(self.root).tick(cleaning, 0)
            self.assertEqual(self.registry.pending_answers(run.id), [recorded])
            self.registry.answer_outcome(run.id, recorded, "unknown")
            [unknown] = self.registry.pending_answers(run.id, include_unknown=True)
            self.assertEqual(self.registry.pending_answers(run.id), [])
            Host(self.root).tick(cleaning, 0)
            self.assertEqual(self.registry.pending_answers(run.id, include_unknown=True), [unknown])
            self.assertEqual(self.registry.get(run.id).reason, "A worker answer is unresolved")
            adapter.inspect.assert_not_called()
            adapter.remove.assert_not_called()
            self.assertFalse(self.registry.get(run.id).delete_requested)
            self.registry.answer_outcome(run.id, unknown, "accepted")
            dependent = self.request(number + 20, predecessor=run.id)

            def observe_with_new_dependent(_run_id: str, _resource_id: str) -> SandboxResource:
                self.submit(dependent)
                return resource

            with patch.object(adapter, "inspect", side_effect=observe_with_new_dependent):
                Host(self.root).tick(cleaning, 0)
            adapter.remove.assert_not_called()
            self.assertFalse(self.registry.get(run.id).delete_requested)
            queued = self.registry.get(dependent.id)
            self.assertEqual(queued.predecessor, run.id)
            Host(self.root).tick(cleaning, 0)
            pending = self.registry.get(run.id)
            self.assertTrue(pending.delete_requested)
            self.assertEqual(pending.delete_acknowledged, not response_lost)
            for _ in range(2):
                Host(self.root).tick(self.registry.get(run.id), 0)
                self.assertTrue(self.registry.get(run.id).reserved)
                self.assertEqual(self.registry.get(run.id).stage, "cleanup")
            adapter.inspect.return_value = None
            Host(self.root).tick(self.registry.get(run.id), 0)
            self.assertEqual(self.registry.get(run.id).stage, "finalize")
            Host(self.root).tick(self.registry.get(run.id), 0)
        adapter.remove.assert_called_once_with(resource)
        final = self.registry.get(run.id)
        self.assertFalse(final.reserved)
        self.assertEqual(final.result_id, receipt.result_id)
        self.assertEqual(self.registry.get(dependent.id), queued)

    def test_remote_cleanup_after_receipt_requires_proven_absence_or_exact_resource(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        submitted = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        terminal = self.registry.change(
            submitted.id,
            lambda run: run.model_copy(
                update={
                    "stage": "archive",
                    "resource_id": "original",
                    "result": Result(outcome="cancelled", reason="Stopped before start"),
                }
            ),
        )
        receipt = accept_result(self.root, terminal, None, None, None)
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            current = Registry(self.root).get(terminal.id)
            self.assertFalse(current.cleanup_requested)
            adapter.inspect.side_effect = OpenSandboxUnavailable("Status unavailable")
            Host(self.root).tick(current, 0)
            self.assertTrue(Registry(self.root).get(terminal.id).reserved)
            adapter.inspect.side_effect = None
            adapter.inspect.return_value = None
            adapter.find.return_value = [SandboxResource("replacement", terminal.id, "fixture:one")]
            Host(self.root).tick(Registry(self.root).get(terminal.id), 0)
            self.assertTrue(Registry(self.root).get(terminal.id).reserved)
            adapter.find.return_value = []
            Host(self.root).tick(Registry(self.root).get(terminal.id), 0)
            Host(self.root).tick(Registry(self.root).get(terminal.id), 0)
            adapter.remove.assert_not_called()
        finished = Registry(self.root).get(terminal.id)
        self.assertFalse(finished.reserved)
        self.assertIsNotNone(finished.finished_at)
        self.assertEqual(ready_result(self.root, terminal.id), receipt)

    def test_first_terminal_stop_view_reconciles_the_bound_journal_before_acceptance(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        submitted = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource("original", submitted.id, "fixture:one")
        runtime = self.registry.change(
            submitted.id,
            lambda run: run.model_copy(
                update={
                    "stage": "observe",
                    "resource_id": resource.id,
                    "prepared_at": 1.0,
                    "start_requested": True,
                    "start_attempt_id": "a" * 32,
                }
            ),
        )
        requested = self.registry.stop(runtime.id, "Stop after the first confirmed start")
        stopping = self.registry.apply(requested, lambda run: run.transition("stop"))
        assert stopping.journal is None and not stopping.start_confirmed
        scope = WorkerScope(
            address=RunAddress(factory_id=self.registry.project_id() or "", run_id=stopping.id),
            resource_id=resource.id,
            start_attempt_id="a" * 32,
        )
        view = ObservationView(
            run_id=stopping.id,
            process="exited",
            journal=DATABASE,
            worker_scope=scope,
            start_receipt=StartReceipt(
                run_id=stopping.id, resource_id=resource.id, start_attempt_id="a" * 32
            ),
            result=Result(outcome="cancelled", reason="Stop after the first confirmed start"),
        )
        assert view.start_receipt is not None
        environment = MagicMock(managed=True)
        environment.binding.return_value.worker_scope = scope
        environment.observe.return_value = view.model_copy(update={"start_receipt": None})
        with self.assertRaisesRegex(Invalid, "another Runtime attempt"):
            Host(self.root).stop(stopping, environment, resource, verify_first=True)
        environment.observe.return_value = view.model_copy(
            update={
                "start_receipt": view.start_receipt.model_copy(
                    update={"resource_id": "replacement"}
                )
            }
        )
        with self.assertRaisesRegex(Invalid, "another Runtime attempt"):
            Host(self.root).stop(stopping, environment, resource, verify_first=True)
        rejected = self.registry.get(stopping.id)
        self.assertIsNone(rejected.journal)
        self.assertFalse(rejected.start_confirmed)
        environment.observe.return_value = view
        Host(self.root).stop(stopping, environment, resource, verify_first=True)
        archived = self.registry.get(stopping.id)
        self.assertEqual(archived.operation, "archive")
        self.assertTrue(archived.start_confirmed)
        self.assertIsNotNone(archived.started_at)
        self.assertEqual(archived.journal, DATABASE)
        self.assertEqual(archived.result, view.result)
        self.assertIsNone(archived.result_id)
        environment.call.assert_not_called()
        source = FactSource(
            address=scope.address,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
        )
        self.assertEqual(self.registry.fact_checkpoint(source).next_fact, 0)

    def test_proven_loss_accepts_once_without_promoting_staged_files(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        submitted = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        active = self.registry.change(
            submitted.id,
            lambda run: run.model_copy(
                update={
                    "stage": "observe",
                    "resource_id": "lost",
                    "prepared_at": 1.0,
                    "started_at": 2.0,
                    "start_requested": True,
                    "start_confirmed": True,
                    "start_attempt_id": "a" * 32,
                }
            ),
        )
        source = FactSource(
            address=RunAddress(factory_id=self.registry.project_id() or "", run_id=active.id),
            resource_id="lost",
            start_attempt_id="a" * 32,
        )
        page = FactPage(
            start=0,
            head=1,
            facts=(
                LedgerFact(source_id=ledger_source_id(active.id, 0), kind="poll", data={"at": 2}),
            ),
        )
        self.registry.apply_fact_page(
            self.registry.fact_checkpoint(source), source, page, session=nullcontext()
        )
        window = ArtifactRange(0, 1)
        body = b"partial private evidence"
        entry = ArtifactEntry(
            0,
            Descriptor(
                f".factory/memory/history/{active.id}/partial",
                "attachment",
                None,
                None,
                digest(body),
                None,
                len(body),
            ),
        )
        pending = self.registry.artifact_checkpoint(source)
        partial_page = ArtifactPage(active.id, window, 1, (entry,))
        self.registry.apply_artifact_page(
            pending, source, window, partial_page, io.BytesIO(body), session=nullcontext()
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = None
        adapter.find.return_value = []
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            Host(self.root).tick(self.registry.get(active.id), 0)
        lost = Registry(self.root).get(active.id)
        self.assertTrue(lost.lost_resource)
        self.assertEqual(lost.operation, "archive")
        Host(self.root).tick(lost, 0)
        accepted = ready_result(self.root, active.id)
        assert accepted is not None and accepted.evidence.kind == "lost"
        self.assertEqual(
            (accepted.evidence.proof.fact_position, accepted.evidence.proof.artifact_position),
            (1, 1),
        )
        self.assertEqual(accept_result(self.root, lost, None, None, None), accepted)
        with database(self.root, control=True) as independent:
            self.assertEqual(artifacts.verified_incoming(independent, active.id), (entry,))
            for table in ("closed_runs", "artifacts", "teacher_jobs", "telemetry_feed"):
                self.assertEqual(
                    independent.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,)
                )
        with self.assertRaisesRegex(StaleCheckpoint, "binding changed"):
            Registry(self.root).apply_artifact_page(
                pending, source, window, partial_page, io.BytesIO(body), session=nullcontext()
            )

    def test_before_start_requires_empty_runtime_positions_at_stop_and_reopen(self) -> None:
        queued = self.submit(self.request(2))
        with database(self.root) as db:
            db.execute("UPDATE isolated_runs SET next_fact=1 WHERE run_id=?", (queued.id,))
        with self.assertRaisesRegex(Invalid, "existing Runtime"):
            self.registry.stop(queued.id, "Stopped before admission")
        with database(self.root) as db:
            db.execute("UPDATE isolated_runs SET next_fact=0 WHERE run_id=?", (queued.id,))
            db.execute("INSERT INTO artifact_blobs(sha256,body) VALUES (?,?)", (digest(b"x"), b"x"))
            db.execute(
                """INSERT INTO incoming_artifacts(run_id,ordinal,path,kind,sha256)
                   VALUES (?,0,?,'attachment',?)""",
                (queued.id, f".factory/memory/history/{queued.id}/contradictory", digest(b"x")),
            )
        with self.assertRaisesRegex(Invalid, "existing Runtime"):
            self.registry.stop(queued.id, "Stopped before admission")
        with database(self.root) as db:
            db.execute("DELETE FROM incoming_artifacts WHERE run_id=?", (queued.id,))
        stopped = self.registry.stop(queued.id, "Stopped before admission")
        receipt = ready_result(self.root, queued.id)
        assert receipt is not None and receipt.evidence.kind == "before_start"
        self.assertEqual(
            Registry(self.root).stop(queued.id, "Late retry").result_id, stopped.result_id
        )
        with database(self.root) as db:
            db.execute("UPDATE isolated_runs SET next_fact=1 WHERE run_id=?", (queued.id,))
        with self.assertRaisesRegex(Invalid, "existing Runtime"):
            ready_result(self.root, queued.id)

    def test_requested_but_proven_unstarted_cancellation_pins_only_the_base_tree(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        graph = fixture.init()["graph"]
        proposal = "e" * 64
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "lib").mkdir()
        owned = self.root / "lib/example.dart"
        owned.write_text("base\n")
        git(self.root, "add", "lib/example.dart")
        git(
            self.root,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "Base",
        )
        base = git(self.root, "rev-parse", "HEAD")
        owned.write_text("owned edit before confirmed start\n")
        requested = self.request(2)
        run = self.submit(
            requested.model_copy(
                update={
                    "request": requested.request.model_copy(update={"task": proposal}),
                    "intake": FrozenIntake(
                        graph=graph,
                        graph_sha256=graph_identity(graph),
                        policy_sha256="0" * 64,
                        source_files={},
                        proposal_id=proposal,
                    ),
                    "profile_id": fixture.config["_project"]["data"]["id"],
                    "collection": CollectionGrant(allowed=False, policy_sha256="0" * 64),
                    "base": Base(commit=base, branch="main"),
                    "reserved": True,
                    "stage": "stopping",
                    "resource_id": str(self.root),
                    "prepared_at": 1.0,
                    "start_requested": True,
                    "start_attempt_id": "a" * 32,
                    "stop_reason": "Stopped before start",
                }
            )
        )
        self.assertIn(
            "lib/example.dart", {path for node in graph["nodes"] for path in node.get("owns", [])}
        )
        environment = Environment(self.root, run)
        environment.bind(str(self.root))
        barrier = environment.directory / "stop.json"
        pid_file = environment.directory / "receiver.pid"
        bare_view = read_observation(environment.directory)
        self.assertEqual(bare_view.process, "unstarted")
        self.assertFalse(pid_file.exists() or barrier.exists() or bare_view.stop_applied)
        scope = read_binding(environment.directory).worker_scope
        assert scope is not None
        view = stop_receiver(environment.directory, "Stopped before start", scope=scope)
        self.assertTrue(barrier.is_file() and view.stop_applied)
        self.assertFalse(pid_file.exists())
        with patch.object(environment, "call", return_value=view.model_dump_json()):
            Host(self.root).stop(run, environment, self.root)
        run = self.registry.get(run.id)
        self.assertEqual(run.operation, "archive")
        self.assertTrue(run.stop_applied)
        with patch("factory.isolated_runs.history.load_config", return_value=fixture.config):
            with self.assertRaisesRegex(Invalid, "cessation are unproved"):
                accept_result(self.root, run, None, None, self.root)
            with self.assertRaisesRegex(Invalid, "cessation are unproved"):
                accept_result(self.root, run, None, None, self.root, prestart=bare_view)
            with self.assertRaisesRegex(Invalid, "another Runtime"):
                accept_result(
                    self.root,
                    run,
                    None,
                    None,
                    self.root,
                    prestart=view.model_copy(update={"worker_scope": None}),
                )
            self.assertEqual(git(self.root, "for-each-ref", f"refs/factory/runs/{run.id}"), "")
            with database(self.root) as db:
                db.execute("UPDATE isolated_runs SET next_fact=1 WHERE run_id=?", (run.id,))
            with self.assertRaisesRegex(Invalid, "existing Runtime"):
                accept_result(self.root, run, None, None, self.root, prestart=view)
            self.assertEqual(git(self.root, "for-each-ref", f"refs/factory/runs/{run.id}"), "")
            with database(self.root) as db:
                db.execute("UPDATE isolated_runs SET next_fact=0 WHERE run_id=?", (run.id,))
            receipt = accept_result(self.root, run, None, None, self.root, prestart=view)
            self.assertEqual(ready_result(self.root, run.id), receipt)
        assert receipt.git.kind == "recovery"
        self.assertEqual(receipt.git.tree, git(self.root, "rev-parse", f"{base}^{{tree}}"))
        self.assertEqual(owned.read_text(), "owned edit before confirmed start\n")
        recovery = receipt.git.head
        ref = f"refs/factory/runs/{run.id}/recovery"
        # Keep the commits reachable even though the dedicated evidence ref moves and disappears.
        git(self.root, "branch", "reachable-recovery", recovery)
        git(self.root, "switch", "reachable-recovery")
        git(self.root, "commit", "--allow-empty", "-m", "Recovery descendant")
        descendant = git(self.root, "rev-parse", "HEAD")
        for target in (base, None):
            if target is None:
                git(self.root, "update-ref", "-d", ref)
            else:
                git(self.root, "update-ref", ref, target)
            for commit in (recovery, descendant):
                with self.subTest(ref=target, commit=commit):
                    with self.assertRaisesRegex(ValueError, "recovery-only snapshot"):
                        self.registry.require_public_base(commit)
                    candidate = self.request(99).model_copy(update={"original_head": commit})
                    with self.assertRaisesRegex(ValueError, "recovery-only snapshot"):
                        self.submit(candidate)
        self.registry.require_public_base(base)

    def test_remote_answer_stops_before_publish_if_owner_requests_stop(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        question = Question(id="question-000000000001", text="Proceed?", opened_at=time.time())
        waiting = self.registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "stage": "waiting",
                    "resource_id": resource.id,
                    "start_confirmed": True,
                    "question": question,
                    "question_at": question.opened_at,
                    "answer": Answer(question=question.id, text="Yes"),
                    "answer_at": question.opened_at,
                }
            ),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def stop_during_upload(
            _resource: SandboxResource,
            _path: str,
            _data: bytes,
            *,
            checkpoint: Callable[[], None],
        ) -> None:
            checkpoint()
            self.registry.stop(run.id, "fixture stop during answer")
            checkpoint()
            self.fail("A stale answer reached publication")

        adapter.write_file.side_effect = stop_during_upload
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            Host(self.root).tick(waiting, 0)
        adapter.write_file.assert_called_once()
        self.assertEqual(self.registry.get(run.id).stop_reason, "fixture stop during answer")

    def test_recover_keeps_remote_checkpoint_that_no_longer_needs_an_adapter(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        stopped = self.registry.stop(run.id, "cancel before setup")
        self.assertTrue(stopped.reserved)
        with patch("factory.isolated_runs.environment.connection_material") as connect:
            self.assertEqual(recover_run(self.root, self.registry, stopped), stopped)
            lost = self.registry.change(
                run.id, lambda current: current.model_copy(update={"lost_resource": True})
            )
            self.assertEqual(recover_run(self.root, self.registry, lost), lost)
            connect.assert_not_called()

    def test_remote_admission_groups_all_pending_requests_and_rechecks_maintenance(self) -> None:
        a = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        b = HostTarget(name="b", origin="https://b.example.invalid", key_env="KEY_B")
        self.root.joinpath(".factory").mkdir()
        host_file = self.root / ".factory/hosts.local.yaml"
        host_file.write_text(
            "hosts:\n  a: {provider: opensandbox, endpoint: https://a.example.invalid, "
            "api_key_env: KEY_A, max_containers: 2}\n"
        )
        queued = [self.remote(n, a) for n in range(1, 101)]
        neighbor = self.remote(101, b)
        local = self.submit(self.request(102))
        groups = self.registry.admit(lambda _config: 4, {b.connection: Reachability()})
        self.assertEqual(groups, {a.connection: a})
        self.assertTrue(self.registry.get(neighbor.id).reserved)
        self.assertTrue(self.registry.get(local.id).reserved)
        self.registry.stop(queued[0].id, "cancel the oldest")
        self.registry.server_state(a, draining=True)
        self.registry.admit(lambda _config: 4, {a.connection: Reachability()})
        self.assertFalse(any(self.registry.get(run.id).reserved for run in queued))
        self.registry.server_state(a, draining=False)
        self.registry.admit(lambda _config: 4, {a.connection: Reachability()})
        self.assertEqual(
            [run.id for run in self.registry.list() if run.target == a and run.reserved],
            [queued[1].id, queued[2].id],
        )
        host_file.write_text(
            host_file.read_text().replace("max_containers: 2", "max_containers: 1")
        )
        self.registry.admit(lambda _config: 5, {a.connection: Reachability()})
        self.assertEqual(sum(run.reserved for run in self.registry.list() if run.target == a), 2)

    def test_remote_create_reconciles_original_attempt_and_one_start_receipt(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _config: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.find.side_effect = [(), (resource,)]
        adapter.create.side_effect = OpenSandboxCreateUnknown("fixture lost the create response")
        adapter.inspect.return_value = resource
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"KEY_A": "fixture-secret"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "prepare", return_value={}) as preparation,
            patch.object(
                Environment, "observe", return_value=Observation(process="unstarted")
            ) as observe,
            patch.object(Environment, "call", return_value="null") as call,
        ):
            host.tick(self.registry.get(run.id), 0)
            self.assertEqual(self.registry.get(run.id).create_count, 1)
            self.assertIsNotNone(self.registry.get(run.id).create_intent)
            host.tick(self.registry.get(run.id), 0)
            prepared = self.registry.get(run.id)
            self.assertEqual(prepared.resource_id, resource.id)
            self.assertEqual(prepared.operation, "startup")
            self.assertIsNone(prepared.create_intent)
            host.tick(prepared, 0)
            unconfirmed = self.registry.get(run.id)
            assert unconfirmed.start_attempt_id is not None
            lease = Lease(run_id=run.id, dispatch="a" * 32, pool="native")
            self.assertFalse(self.registry.worker_lease(lease, 1))
            observe.return_value = Observation(
                process="alive",
                start_receipt=StartReceipt(
                    run_id=run.id,
                    resource_id=resource.id,
                    start_attempt_id="b" * 32,
                ),
            )
            host.tick(unconfirmed, 0)
            self.assertFalse(self.registry.get(run.id).start_confirmed)
            observe.return_value = Observation(
                process="alive",
                start_receipt=StartReceipt(
                    run_id=run.id,
                    resource_id=resource.id,
                    start_attempt_id=unconfirmed.start_attempt_id,
                ),
            )
            host.tick(self.registry.get(run.id), 0)
            self.assertTrue(self.registry.get(run.id).start_confirmed)
        adapter.create.assert_called_once_with(run.id, "fixture:one")
        preparation.assert_called_once()
        self.assertEqual(call.call_count, 1)

    def test_fresh_worktree_pilot_requests_start_before_ledger_creation(self) -> None:
        checksum = "a" * 64
        run = self.submit(self.request(2).model_copy(update={"pilot_bundle_sha256": checksum}))
        self.registry.admit(lambda _config: 1)
        workspace = self.root / "fresh-worktree"
        workspace.mkdir()
        prepared = self.registry.change(
            run.id,
            lambda current: current.transition(
                "ready", resource_id=str(workspace), prepared_at=1.0
            ),
        )
        control = Environment(self.root, prepared).directory
        control.mkdir(parents=True)
        binding = Binding(
            run_id=run.id,
            workspace=str(workspace),
            config_path=run.config_path,
            task=f"factory-pilot:sha256:{checksum}",
            mode="worktree",
            pilot_bundle_sha256=checksum,
        )
        atomic_json(control / "start.json", binding.model_dump())
        self.assertFalse((workspace / DATABASE).exists())
        self.assertFalse(prepared.start_requested)

        with (
            patch.object(Environment, "reconcile", return_value=workspace),
            patch.object(Environment, "observe", return_value=Observation(process="unstarted")),
            patch.object(Environment, "call") as call,
        ):
            Host(self.root).tick(prepared, 0)

        call.assert_called_once_with(workspace, "start", detach=True)
        started = self.registry.get(run.id)
        self.assertTrue(started.start_requested)
        self.assertIsNone(started.wait_reason)

    def test_stop_during_policy_check_prevents_remote_start(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        prepared = self.registry.change(
            run.id,
            lambda current: current.transition("ready", resource_id=resource.id, prepared_at=1.0),
        )
        entered, release = Event(), Event()
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def pending_policy(_resource: SandboxResource) -> None:
            entered.set()
            self.assertTrue(release.wait(5))

        adapter.verify_egress.side_effect = pending_policy
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "observe", return_value=Observation(process="unstarted")),
            patch.object(Environment, "call", return_value="null") as call,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(host.tick, prepared, 0)
            try:
                self.assertTrue(entered.wait(5))
                self.registry.stop(run.id, "fixture stop")
            finally:
                release.set()
            future.result(5)
            call.assert_not_called()
            call.return_value = ObservationView(
                run_id=run.id, process="unstarted", stop_applied=True
            ).model_dump_json()
            host.tick(self.registry.get(run.id), 0)
        archived = self.registry.get(run.id)
        self.assertEqual(archived.operation, "archive", archived.reason)
        self.assertEqual(archived.result, Result(outcome="cancelled", reason="fixture stop"))

    def test_stop_during_remote_start_attachment_prevents_command(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        prepared = self.registry.change(
            run.id,
            lambda current: current.transition("ready", resource_id=resource.id, prepared_at=1.0),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def stop_after_attachment(
            _resource: SandboxResource,
            _argv: tuple[str, ...],
            *,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            self.registry.stop(run.id, "fixture stop after attachment")
            assert checkpoint is not None
            checkpoint()
            self.fail("A stopped run reached the command sender")

        adapter.call.side_effect = stop_after_attachment
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "observe", return_value=Observation(process="unstarted")),
        ):
            Host(self.root).tick(prepared, 0)
        adapter.call.assert_called_once()
        stopped = self.registry.get(run.id)
        self.assertEqual(stopped.stop_reason, "fixture stop after attachment")
        self.assertFalse(stopped.start_confirmed)

    def assert_no_preparation_after_egress_stop(self, policy_read: int) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        preparing = self.registry.change(
            run.id, lambda current: current.model_copy(update={"resource_id": resource.id})
        )
        adapter = OpenSandboxAdapter(
            endpoint=target.origin,
            tls=ssl.create_default_context(),
            api_key="fixture-key",
            project_id="fixture-project",
            credential_names=("OPENAI_API_KEY",),
            credential_environment={"OPENAI_API_KEY": "fixture-model"},
        )
        checked = 0

        def verify_policy(_resource: SandboxResource) -> None:
            nonlocal checked
            checked += 1
            if checked == policy_read:
                self.registry.stop(run.id, "fixture stop")

        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "reconcile", return_value=resource),
            patch("factory.isolated_runs.environment.package_base", return_value="b" * 40),
            patch.object(adapter, "verify_egress", side_effect=verify_policy),
            patch.object(adapter, "call", return_value="yes\n") as commands,
            patch.object(adapter, "upload") as upload,
            patch.object(adapter, "write_file") as write,
        ):
            Host(self.root).tick(preparing, 0)

        self.assertEqual(checked, policy_read)
        self.assertEqual(self.registry.get(run.id).stop_reason, "fixture stop")
        if policy_read < 3:
            upload.assert_not_called()
            commands.assert_not_called()
        else:
            upload.assert_called_once()
            self.assertFalse(
                any("remote-preflight" in call.args[1] for call in commands.call_args_list)
            )
        write.assert_not_called()

    def test_stop_during_first_preparation_policy_check_prevents_bundle_upload(self) -> None:
        self.assert_no_preparation_after_egress_stop(1)

    def test_stop_during_second_preparation_policy_check_prevents_bundle_upload(self) -> None:
        self.assert_no_preparation_after_egress_stop(2)

    def test_stop_during_final_preparation_policy_check_prevents_credential_write(self) -> None:
        self.assert_no_preparation_after_egress_stop(3)

    def test_definitive_create_rejection_after_stop_settles_the_intent(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.find.return_value = ()

        def stop_then_reject(_run_id: str, _image: str) -> SandboxResource:
            self.registry.stop(run.id, "fixture stop")
            raise OpenSandboxCreateRejected("fixture permanently refused create")

        adapter.create.side_effect = stop_then_reject
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            host.tick(self.registry.get(run.id), 0)
            stopped = self.registry.get(run.id)
            self.assertEqual(stopped.operation, "stop")
            self.assertIsNone(stopped.create_intent)
            host.tick(stopped, 0)
        self.assertEqual(self.registry.get(run.id).operation, "archive")
        adapter.create.assert_called_once()

    def test_stop_before_create_intent_settles_without_connecting(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        stopped = self.registry.stop(run.id, "fixture stop before creation")
        with patch("factory.isolated_runs.environment.sandbox_adapter") as adapter:
            Host(self.root).tick(stopped, 0)
            adapter.assert_not_called()
        archived = self.registry.get(run.id)
        self.assertEqual(archived.operation, "archive")
        self.assertEqual(
            archived.result,
            Result(outcome="cancelled", reason="fixture stop before creation"),
        )

    def test_no_progress_at_original_checkpoint_blocks_recovery_after_restart(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-resource", run_id=run.id, image="fixture:one")
        receipt = StartReceipt(run_id=run.id, resource_id=resource.id, start_attempt_id="a" * 32)
        run = self.registry.change(
            run.id,
            lambda current: current.transition("ready").transition(
                "started",
                resource_id=resource.id,
                start_attempt_id=receipt.start_attempt_id,
                start_confirmed=True,
            ),
        )
        journal = JournalStatus(revision=1, status="active", nodes={}, answers={})
        observation = Observation(
            process="alive",
            journal="fixture-journal",
            journal_status=journal,
            start_receipt=receipt,
        )
        remote = create_autospec(Environment, instance=True)
        remote.reconcile.return_value = resource
        remote.observe.return_value = observation
        host = Host(self.root)

        with patch("factory.isolated_runs.host.Environment", return_value=remote):
            host.tick(run, 0)
            for _ in range(2):
                remote.observe.side_effect = OpenSandboxUnavailable("Connection interrupted")
                host.tick(host.registry.get(run.id), 0)
                disconnected = host.registry.get(run.id)
                self.assertEqual(disconnected.operation, "observation")
                self.assertEqual(disconnected.wait_reason, "connectivity")
                remote.observe.side_effect = None
                host.tick(disconnected, 0)
                self.assertIsNone(host.registry.get(run.id).wait_reason)

            remote.observe.return_value = observation.model_copy(update={"unresolved_nodes": ["a"]})
            host.tick(host.registry.get(run.id), 0)
            self.assertEqual(host.registry.get(run.id).operation, "reconciliation")
            host = Host(self.root)
            remote.observe.return_value = observation
            for _ in range(3):
                host.tick(host.registry.get(run.id), 0)
                blocked = host.registry.get(run.id)
                self.assertEqual(blocked.operation, "reconciliation")
                self.assertEqual(blocked.recovery_seen, (blocked.recovery_hold,))
                self.assertEqual(blocked.public()["next_action"], "recover")
                self.assertTrue(blocked.reserved)

            remote.observe.return_value = observation.model_copy(
                update={"journal_status": journal.model_copy(update={"revision": 2})}
            )
            host.tick(blocked, 0)

        resumed = host.registry.get(run.id)
        self.assertEqual(resumed.operation, "observation")
        self.assertIsNone(resumed.recovery_hold)
        self.assertNotEqual(resumed.recovery_seen, blocked.recovery_seen)
        remote.call.assert_not_called()

    def test_request_is_replayed_before_mutable_inputs_are_read(self) -> None:
        run = self.request(1)

        def unexpected() -> Run:
            self.fail("Retry recaptured mutable inputs")

        self.assertFalse(self.registry.list())
        self.assertFalse((self.root / ".factory").exists())
        self.assertEqual(self.submit(run), run)
        self.assertEqual(Registry(self.root).submit(run.request, run.config_path, unexpected), run)
        with self.assertRaisesRegex(Invalid, "different inputs"):
            self.registry.submit(
                run.request.model_copy(update={"task": "different"}), run.config_path, unexpected
            )
        self.assertEqual(self.registry.list(), [run])

    def test_provider_pause_recommends_rechecking_the_same_session_when_due(self) -> None:
        run = self.submit(self.request(2))
        self.registry.admit(lambda _: 1)
        run = self.registry.change(
            run.id, lambda latest: latest.transition("ready").transition("started")
        )
        live: dict[str, object] = {
            "probe": "ok",
            "resource_state": "running",
            "receiver": "alive",
        }
        for kind, resume, reason, action in (
            ("authorization", None, "provider_authorization", "inspect"),
            ("retry", None, "provider_pause_without_deadline", "inspect"),
            ("retry", 101.0, "provider_pause", "wait"),
            ("retry", 100.0, "provider_retry_due", "recheck"),
            ("rate_limit", 99.0, "provider_retry_due", "recheck"),
        ):
            with self.subTest(kind=kind, resume_after=resume):
                live["routes"] = [{"provider_pause": {"kind": kind, "resume_after": resume}}]
                self.assertEqual(_assessment(run, live, 100.0), ("waiting", reason, action))

    def test_retro_keeps_run_and_worker_wait_intervals_after_archive(self) -> None:
        run = self.submit(self.request(2))
        self.registry.admit(lambda _: 1)
        first, second = "a" * 32, "b" * 32

        def checkpoint(reason: WaitReason | None, now: float) -> None:
            with patch("factory.database.sqlite.isolated_run_registry.time.time", return_value=now):
                self.registry.change(
                    run.id, lambda stored: stored.model_copy(update={"wait_reason": reason})
                )
            self.registry = Registry(self.root)

        checkpoint("host_slot", 100.0)
        checkpoint("host_slot", 500.0)
        checkpoint(None, 820.0)
        with database(self.root) as connection:
            connection.executemany(
                """INSERT INTO worker_requests(run_id,dispatch_id,pool,source,status,requested_at,
                granted_at) VALUES (?, ?, 'native', 'isolated', 'released', 820, 1060)""",
                [(run.id, first), (run.id, second)],
            )

        host = Host(self.root)
        pause: ProviderPause = {"kind": "retry", "resume_after": None}
        paused = [
            RoleRoute(dispatch_id=dispatch, provider_pause=pause) for dispatch in (first, second)
        ]
        for now, routes in (
            (1060.0, paused),
            (1120.0, []),
            (1300.0, [RoleRoute(dispatch_id=first, provider_pause_ended=True)]),
        ):
            with patch("factory.isolated_runs.host.time.time", return_value=now):
                host.apply_view(
                    self.registry.get(run.id),
                    Observation(process="alive", journal="fixture-journal", role_routes=routes),
                )
            host = Host(self.root)
        archived = self.registry.change(
            run.id,
            lambda latest: latest.transition(
                "failed", result=Result(outcome="failed", reason="fixture")
            ),
        )
        archived = self.registry.change(
            archived.id, lambda current: current.model_copy(update={"journal": None})
        )
        receipt = accept_result(self.root, archived, None, None, None)
        assert ready_result(self.root, archived.id) == receipt
        self.registry.finalize(run.id)
        retro = retro_summary(self.root, run.id)
        self.assertIsNotNone(retro)
        assert retro is not None
        self.assertEqual(
            retro["run_waits"], {"host_slot": {"measured_seconds": 720.0, "incomplete": 0}}
        )
        self.assertEqual(
            retro["worker_waits"],
            {
                first: {
                    "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                    "provider": {"measured_seconds": 240.0, "incomplete": 0},
                },
                second: {
                    "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                    "provider": {"measured_seconds": None, "incomplete": 1},
                },
            },
        )
        self.assertEqual(
            retro["waits"],
            {
                "host_slot": {"measured_seconds": 720.0, "incomplete": 0},
                "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                "provider": {"measured_seconds": 240.0, "incomplete": 1},
            },
        )

    def test_remote_owner_deadline_uses_original_question_epoch_and_timely_answer(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        question = Question(id="fixture-question", text="Continue?", opened_at=100.0)
        deadline = 110.0
        reply = Answer(question=question.id, text="Continue")

        def waiting(number: int) -> Run:
            run = self.remote(number, target)
            self.registry.admit(lambda _: 2, {target.connection: Reachability()})
            return self.registry.change(
                run.id,
                lambda current: (
                    current.transition("ready")
                    .transition(
                        "started",
                        answer_timeout=10,
                        start_attempt_id="a" * 32,
                        start_confirmed=True,
                    )
                    .transition(
                        "question",
                        question=question,
                        question_at=question.opened_at,
                    )
                ),
            )

        first, second = waiting(1), waiting(2)
        running = Lease(run_id=first.id, dispatch="b" * 32, pool="native")
        waiting_worker = Lease(run_id=second.id, dispatch="c" * 32, pool="native")
        self.assertTrue(self.registry.worker_lease(running, 1))
        self.assertFalse(self.registry.worker_lease(waiting_worker, 1))
        with patch("factory.isolated_runs.host.time.time", return_value=deadline - 1):
            accepted = answer(self.registry, first.id, reply)
        with patch("factory.isolated_runs.host.time.time", return_value=deadline):
            self.assertEqual(answer(self.registry, first.id, reply), accepted)
            self.assertEqual(self.registry.expire_questions(first.id), accepted)
            with self.assertRaisesRegex(Invalid, "deadline expired"):
                answer(self.registry, second.id, reply)
            timed_out = Registry(self.root).expire_questions(second.id)
        self.assertIsNone(timed_out.stop_reason)
        self.assertTrue(timed_out.reserved)
        self.assertEqual(timed_out.public()["answer_deadline"], deadline)
        self.assertTrue(timed_out.public()["answer_expiry_pending"])
        expiry = timed_out.pending_expiry
        assert expiry is not None
        self.assertEqual((expiry.question_id, expiry.dispatch_id), (question.id, "a" * 32))
        applied = self.registry.expiry_outcome(
            second.id, ExpiryReceipt(command=expiry, applied=True)
        )
        self.assertEqual(applied.stop_reason, TIMEOUT_REASON)
        self.assertTrue(applied.reserved)
        with database(self.root) as db:
            statuses = dict(db.execute("SELECT dispatch_id,status FROM worker_requests"))
        self.assertEqual(
            statuses, {running.dispatch: "granted", waiting_worker.dispatch: "released"}
        )

    def test_frame_turn_reads_worker_answers_together_and_rechecks_before_sending(self) -> None:
        host = Host(self.root)
        worktrees = [self._started_worktree(i) for i in (2, 4)]
        question = PilotQuestionView(
            id="same",
            text="Choose",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=0,
            delivery="open",
        )
        for run, _, _ in worktrees:
            self.registry.change(run.id, lambda r: r.model_copy(update={"questions": (question,)}))
        runs = self.registry.list(open_only=True)
        first, second = runs
        writer = Registry(self.root)
        stale = writer.record_answer(first.id, question.id, "one", False)

        with patch.object(registry_module, "database", wraps=database) as opened:
            self.assertEqual(host.registry.live_answer_states([]), {})
            opened.assert_not_called()
            hints = host.registry.live_answer_states([first.id, second.id])
            self.assertEqual(hints, {first.id: {"same": "recorded"}, second.id: {}})
            opened.assert_called_once()

        with (
            WorkSlots[str, None]("test-command", 2) as commands,
            patch.object(Environment, "managed", True),
            patch.object(host, "apply_pilot_answers") as send,
        ):
            live = _LiveWork(
                MagicMock(), MagicMock(), MagicMock(), MagicMock(), commands, poll_due=False
            )
            for run, env, path in worktrees:
                live.runs[run.id] = _LiveRun(_binding_key(run), route=(env, path))
            now = time.monotonic()
            host._service_live(live, runs, 1, now)
            self.assertFalse(commands.occupied(first.id), "no verified route on a frame-only turn")
            for state in live.runs.values():
                state.verified_until = now + 4
            writer.begin_answer_delivery(first, stale)
            host._offer_command(live, live.runs[first.id], first, now, hints[first.id])
            commands._jobs[first.id].result(timeout=2)
            send.assert_not_called()
            writer.record_answer(second.id, question.id, "two", False)
            host._service_live(live, runs, 1, now)
            self.assertFalse(commands.occupied(first.id))
            commands._jobs[second.id].result(timeout=2)
            send.assert_called_once_with(second, worktrees[1][1].directory, fence_delivery=True)

    def test_pinned_deadlines_stay_scoped_to_each_worker_question(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        running = self.registry.change(
            run.id,
            lambda current: current.transition("ready").transition(
                "started",
                answer_timeout=10,
                start_attempt_id="a" * 32,
                start_confirmed=True,
            ),
        )
        with patch("factory.isolated_runs.host.time.time", return_value=200.0):
            self.assertEqual(self.registry.expire_questions(run.id), running)

        def question(number: int, opened_at: float, epoch: int = 0) -> PilotQuestionView:
            return PilotQuestionView(
                id=f"question-{number}",
                text="Continue?",
                purpose="choice",
                dispatch_id=f"{number:032x}",
                epoch=epoch,
                opened_at=opened_at,
                delivery="open",
            )

        first, second = question(1, 100.0), question(2, 101.0)
        self.registry.change(
            run.id,
            lambda current: current.model_copy(update={"questions": (first, second)}),
        )
        with patch("factory.isolated_runs.host.time.time", return_value=109.0):
            saved = self.registry.record_answer(run.id, first.id, "Continue", False)
        waiting = Registry(self.root)
        waiting.answer_outcome(run.id, saved, "unknown")
        active = waiting.get(run.id)
        state = _LiveRun(_binding_key(active))
        hints = waiting.live_answer_states([run.id])[run.id]
        with patch("factory.isolated_runs.host.time.time", return_value=110.0):
            self.assertFalse(Host._command_due(active, state, hints, now=1, poll_due=True))
            self.assertIsNone(waiting.expire_questions(run.id).pending_expiry)
        with patch("factory.isolated_runs.host.time.time", return_value=111.0):
            self.assertTrue(Host._command_due(active, state, hints, now=1, poll_due=True))
            with ThreadPoolExecutor(max_workers=2) as pool:
                timer = pool.submit(waiting.expire_questions, run.id)
                late = pool.submit(waiting.record_answer, run.id, second.id, "Late", False)
                timer.result()
                rejected = late.result()
            self.assertEqual(rejected.state, "rejected")
            self.assertEqual(rejected.reason, TIMEOUT_REASON)
        current = waiting.get(run.id)
        questions = current.public()["questions"]
        assert isinstance(questions, list)
        self.assertEqual([q["answer_deadline"] for q in questions], [110.0, 111.0])
        expiry = current.pending_expiry
        assert expiry is not None
        self.assertEqual(expiry.question_id, second.id)
        self.assertEqual(len(current.question_expiries), 1)
        receipt = ExpiryReceipt(command=expiry, applied=False)
        waiting.expiry_outcome(run.id, receipt)
        reopened = Registry(self.root)
        self.assertEqual(reopened.expiry_outcome(run.id, receipt), waiting.get(run.id))
        self.assertEqual(reopened.record_answer(run.id, second.id, "Late", False), rejected)
        self.assertEqual(
            reopened.record_answer(run.id, first.id, "Continue", False).state, "unknown"
        )
        third = question(3, 115.0, epoch=1)
        reopened.change(
            run.id,
            lambda current: current.model_copy(update={"questions": (third,)}),
        )
        with patch("factory.isolated_runs.host.time.time", return_value=116.0):
            self.assertIsNone(reopened.expire_questions(run.id).pending_expiry)
            self.assertIsNone(reopened.get(run.id).stop_reason)
            lease = Lease(run_id=run.id, dispatch=third.dispatch_id, pool="native")
            self.assertTrue(reopened.worker_lease(lease, 1))
            recorded = reopened.record_answer(run.id, third.id, "On time", False)
            self.assertEqual(reopened.pending_answers(run.id), [recorded])
            self.assertEqual(
                [a.question_id for a in reopened.pending_answers(run.id, include_unknown=True)],
                [third.id, first.id],
            )
            reopened.answer_outcome(run.id, recorded, "accepted")
        with patch("factory.isolated_runs.host.time.time", return_value=126.0):
            # The next View has not closed the question yet. An unrelated frame cannot expire it.
            active = reopened.get(run.id)
            state.verified_until = 10
            hints = reopened.live_answer_states([run.id])[run.id]
            self.assertFalse(Host._command_due(active, state, hints, now=1, poll_due=False))
            self.assertIsNone(reopened.expire_questions(run.id).pending_expiry)

    def test_remote_expiry_retries_same_command_and_does_not_stop_on_refusal(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture", run_id=run.id, image="fixture:one")
        waiting = self.registry.change(
            run.id,
            lambda current: (
                current.transition("ready")
                .transition(
                    "started",
                    answer_timeout=10,
                    start_attempt_id="a" * 32,
                    start_confirmed=True,
                    resource_id=resource.id,
                )
                .transition(
                    "question",
                    question=Question(id="question-1", text="Continue?", opened_at=100.0),
                )
            ),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource
        calls: list[str] = []

        def deliver(_resource: SandboxResource, argv: tuple[str, ...], **kwargs: object) -> str:
            self.assertIn("question-expiry", argv)
            calls.append(argv[-1])
            if len(calls) == 1:
                raise OpenSandboxUnavailable("Lost expiry receipt")
            command = QuestionExpiry.model_validate_json(argv[-1])
            return ExpiryReceipt(command=command, applied=False).model_dump_json()

        adapter.call.side_effect = deliver
        with (
            patch.dict(os.environ, {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch("factory.isolated_runs.host.time.time", return_value=111.0),
        ):
            Host(self.root).tick(waiting, 0)
            pending = self.registry.get(run.id)
            self.assertTrue(pending.reserved)
            self.assertIsNotNone(pending.pending_expiry)
            host = Host(self.root)
            for current in (waiting, pending):
                state = _LiveRun(_binding_key(current), verified_until=2)
                self.assertFalse(host._command_due(current, state, {}, now=1, poll_due=False))
                self.assertTrue(host._command_due(current, state, {}, now=1, poll_due=True))
            host.tick(pending, 0)
            settled = self.registry.get(run.id)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIsNone(settled.stop_reason)
        self.assertIsNone(settled.pending_expiry)
        self.assertTrue(settled.reserved)

    def test_admission_reads_private_bases_once_per_snapshot_only_for_public_roots(self) -> None:
        parent = self.submit(self.request(2).transition("admitted", reserved=True))
        for number in (4, 6):
            self.submit(self.request(number, predecessor=parent.id))
        with patch.object(
            registry_module, "_private_bases", wraps=registry_module._private_bases
        ) as bases:
            self.registry.admit(lambda _: 1)
            bases.assert_not_called()
            for number in (8, 10):
                self.submit(self.request(number))
            self.registry.admit(lambda _: 1)
            bases.assert_called_once()
            self.registry.admit(lambda _: 1)
            self.assertEqual(bases.call_count, 2)
        self.assertEqual(
            [run.wait_reason for run in self.registry.list() if not run.reserved],
            ["dependency", "dependency", "project_slot", "project_slot"],
        )

    def test_root_rechecks_the_same_base_after_a_temporary_admission_failure(self) -> None:
        submitted = self.submit(self.request(2))
        known = ("b" * 40,)
        with (
            patch.object(registry_module, "_private_bases", return_value=known),
            patch.object(
                registry_module,
                "require_public_base",
                side_effect=[OSError("Git unavailable"), OSError("Git unavailable"), None],
            ) as verify,
        ):
            self.registry.admit(lambda _: 1)
            blocked = self.registry.get(submitted.id)
            self.assertFalse(blocked.reserved)
            self.assertEqual(blocked.wait_reason, "configuration")
            self.assertEqual(blocked.reason, "Git unavailable")
            self.assertEqual(blocked.base, submitted.base)
            facts = saved_facts(self.registry, submitted.id)
            Registry(self.root).admit(lambda _: 1)
            self.assertEqual(self.registry.get(submitted.id), blocked)
            self.assertEqual(saved_facts(self.registry, submitted.id), facts)
            Registry(self.root).admit(lambda _: 1)
            self.assertEqual(verify.call_count, 3)
            self.assertEqual(
                [item.args for item in verify.call_args_list], [(self.root, BASE, known)] * 3
            )
        admitted = self.registry.get(submitted.id)
        self.assertTrue(admitted.reserved)
        self.assertEqual(admitted.base, submitted.base)
        self.assertIsNone(admitted.wait_reason)

    def test_one_slot_for_both_modes_with_two_concurrent_admissions(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: Registry(self.root).admit(lambda _config: 1), range(2)))
        self.assertTrue(self.registry.get(one.id).reserved)
        self.assertFalse(self.registry.get(two.id).reserved)
        self.registry.admit(lambda _config: 2)
        self.assertTrue(self.registry.get(two.id).reserved)

    def test_reopened_registry_keeps_six_admissions_and_original_waiter_order(self) -> None:
        runs = [
            self.submit(self.request(number).model_copy(update={"mode": "container"}))
            for number in range(1, 8)
        ]
        self.registry.admit(lambda _config: 6)
        reopened = Registry(self.root)
        reopened.admit(lambda _config: 6)
        original = reopened.list()
        self.assertEqual([run.id for run in original if run.reserved], [run.id for run in runs[:6]])
        self.assertEqual(original[-1].id, runs[-1].id)
        self.assertEqual(original[-1].wait_reason, "project_slot")
        stopped = reopened.stop(runs[0].id, "Addressed stop")
        self.assertTrue(stopped.reserved)
        reopened.admit(lambda _config: 6)
        self.assertFalse(reopened.get(runs[-1].id).reserved)
        reopened.change(
            runs[0].id,
            lambda run: run.model_copy(update={"reserved": False, "finished_at": 8.0}),
        )
        reopened.admit(lambda _config: 6)
        resumed = reopened.list()
        self.assertEqual([run.id for run in resumed if run.reserved], [run.id for run in runs[1:]])

    def test_submission_during_idle_handoff_is_observed_by_a_host(self) -> None:
        run = self.request(1)
        passes: list[Host] = []

        def idle_pass(host: Host) -> None:
            passes.append(host)
            if len(passes) == 1:
                self.submit(run)
                wake(self.root, start=lambda *_args, **_kwargs: serve(self.root))
            else:
                self.registry.stop(run.id, "idle handoff fixture settled")

        with patch.object(Host, "serve", new=idle_pass):
            serve(self.root)
        self.assertEqual(len(passes), 2)
        self.assertIsNotNone(self.registry.get(run.id).finished_at)

    def test_lost_docker_start_reply_reuses_the_running_resource(self) -> None:
        run = self.submit(self.request(1))
        self.registry.admit(lambda _: 1)
        running = Container(run.id, "1" * 64, "image", True, "running", None, False)
        created = replace(running, running=False, status="created")
        current = self.registry.change(
            run.id, lambda saved: saved.model_copy(update={"resource_id": created.id})
        )
        environment = MagicMock()
        environment.engine.start.side_effect = OSError("Lost response")
        environment.engine.inspect.return_value = running
        observed = Host(self.root).start_container(current, environment, created)
        self.assertEqual(observed, running)
        environment.engine.start.assert_called_once_with(created)
        environment.engine.inspect.assert_called_once_with(run.id, created.id)
        self.assertEqual(self.registry.get(run.id), current)

    def test_docker_preparation_rejects_incompatible_standalone_review_before_worker_start(
        self,
    ) -> None:
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        fixture.enable_verifier()
        config = fixture.config
        graph = expand_intake_checks(fixture.g, config)
        configure_verifier(graph, config)
        qualified: Model = {"id": "qualified-model", "effort": "medium"}
        config["models"]["qualified"] = qualified
        config["models"]["other"] = {**qualified, "effort": "high"}
        profile_ids = {agent["profile"] for agent in graph["agents"].values()}
        profile_ids.update(config["_defaults"][role] for role in ("judge", "reviewer"))
        for profile_id in profile_ids:
            profile = config["profiles"][profile_id]
            profile["runner"] = "acpx"
            profile["connection"] = "zcode"
            profile["model"] = "qualified"
            profile.pop("escalation", None)
        reviewer = config["profiles"][config["_defaults"]["reviewer"]]
        reviewer["capabilities"]["web"] = False
        reviewer["model"] = "other"
        locked: LockedGraph = {
            **graph,
            "sources": {
                name: lock_source(fixture.root, source) for name, source in graph["sources"].items()
            },
        }
        intake = FrozenIntake(
            proposal_id="a" * 64,
            graph=locked,
            graph_sha256=graph_identity(locked),
            policy_sha256="b" * 64,
            source_files={},
        )
        initial = self.request(1)
        git(self.root, "init", "-q", "-b", "main")
        git(
            self.root,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "Fixture base",
        )
        base = Base(commit=git(self.root, "rev-parse", "HEAD"), branch="main")
        resource = Container(initial.id, "1" * 64, "image", True, "running", None, False)
        self.submit(
            initial.model_copy(
                update={
                    "request": initial.request.model_copy(update={"task": intake.proposal_id}),
                    "intake": intake,
                    "base": base,
                    "resource_id": resource.id,
                    "start_attempt_id": "2" * 32,
                }
            )
        )
        self.registry.admit(lambda _: 1)
        run = self.registry.get(initial.id)
        environment = Environment(self.root, run)
        engine = create_autospec(DockerAdapter, instance=True)
        environment.engine = engine
        client = self.root / "mock-acpx"
        client.write_bytes(b"ACPX")
        supervisor = MagicMock(
            acpx_sha256=digest(client.read_bytes()),
            connection="zcode",
            model=qualified["id"],
            effort=qualified["effort"],
        )
        supervisor.backend_argv.return_value = [
            str(client),
            *config["acpx"]["connections"]["zcode"].get("args", []),
        ]

        def prepare(*args: object, **kwargs: object) -> dict[str, object]:
            with chdir(fixture.root):
                preflight(Path(run.config_path), None, managed=True)
            return {}

        engine.prepare.side_effect = prepare
        with (
            patch("factory.isolated_runs.host.Environment", return_value=environment),
            patch("factory.isolated_runs.environment.WORKSPACE", str(fixture.root)),
            patch("factory.isolated_runs.receiver_prepare.SCRATCH", str(environment.directory)),
            patch("factory.isolated_runs.receiver_prepare.load_config", return_value=config),
            patch("factory.isolated_runs.receiver_prepare.load_run_intake", return_value=graph),
            patch(
                "factory.isolated_runs.linux_supervisor.docker_configuration",
                return_value=supervisor,
            ),
            patch("factory.adapters.acpx_adapter.executable", return_value=str(client)),
            patch("factory.isolated_runs.receiver_driver.drive_pilot_attempt") as worker,
            patch.object(Host, "sample", side_effect=lambda current, *_: current),
        ):
            Host(self.root).prepare(run, environment, resource, 0)
        rejected = self.registry.get(run.id)
        self.assertIsNotNone(rejected.result)
        self.assertEqual(rejected.operation, "archive")
        self.assertIn("Docker Review role reviewer", rejected.reason or "")
        self.assertFalse(rejected.start_requested)
        self.assertFalse(rejected.worker_admissions)
        self.assertFalse((environment.directory / "start-receipt.json").exists())
        worker.assert_not_called()

    def test_docker_create_rejection_settles_original_intent_after_owner_stop(self) -> None:
        run = self.submit(self.request(1))
        self.registry.admit(lambda _: 1)
        host = Host(self.root)
        current = host.update(self.registry.get(run.id), create_intent="d" * 32)
        stopped = self.registry.stop(run.id, "Stop the exact request")
        self.assertEqual(stopped.create_intent, current.create_intent)
        result = host.confirm_create_rejection(current, "Daemon rejected Docker creation")
        self.assertEqual(result.operation, "stop")
        self.assertIsNone(result.create_intent)
        self.assertIsNone(result.resource_id)

    def test_live_bound_pool_wait_can_reopen_admission_without_journal_progress(self) -> None:
        run = self.submit(self.request(1))
        self.registry.admit(lambda _: 1)
        original = self.registry.change(
            run.id,
            lambda saved: saved.model_copy(
                update={"stage": "reconcile", "reason": "Same checkpoint", "recovery_hold": "hold"}
            ),
        )
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=run.id),
            resource_id="a" * 64,
            start_attempt_id="b" * 32,
        )
        waiting = Observation(
            run_id=run.id,
            process="alive",
            worker_scope=scope,
            worker_requests=[Lease(run_id=run.id, dispatch="c" * 32, pool="acpx")],
        )
        host = Host(self.root)
        self.assertEqual(host.restore_pool_wait(original, waiting, ["unknown-node"]), original)
        unscoped = waiting.model_copy(update={"worker_scope": None})
        self.assertEqual(host.restore_pool_wait(original, unscoped, []), original)
        resumed = host.restore_pool_wait(original, waiting, [])
        self.assertEqual(resumed.stage, "observe")
        self.assertIsNone(resumed.recovery_hold)

    def test_addressed_docker_receiver_starts_once_with_private_creation_mask(self) -> None:
        run = self.request(1)
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        graph = expand_intake_checks(fixture.g, fixture.config)
        locked: LockedGraph = {
            **graph,
            "sources": {
                name: lock_source(fixture.root, source) for name, source in graph["sources"].items()
            },
        }
        intake = FrozenIntake(
            proposal_id="a" * 64,
            graph=locked,
            graph_sha256=graph_identity(locked),
            policy_sha256="b" * 64,
            source_files={},
        )
        resource_id = "c" * 64
        start_id = "a" * 32
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=run.id),
            resource_id=resource_id,
            start_attempt_id=start_id,
        )
        binding = Binding(
            run_id=run.id,
            workspace=str(self.root),
            config_path=run.config_path,
            mode="container",
            task=intake.proposal_id,
            resource_id=resource_id,
            start_attempt_id=start_id,
            worker_scope=scope,
            intake=intake,
        )
        atomic_json(self.root / "start.json", binding.model_dump(mode="json"))
        atomic_json(
            self.root / "start-intent.json",
            StartReceipt(
                run_id=run.id, resource_id=resource_id, start_attempt_id=start_id
            ).model_dump(),
        )
        with (
            patch("factory.isolated_runs.receiver_lifecycle.subprocess.Popen") as spawn,
            patch("factory.isolated_runs.receiver_read.process_started", return_value="launcher"),
        ):
            spawn.return_value.pid = 5678
            self.assertIsNone(remote_start(self.root, resource_id, start_id))
            self.assertIsNone(remote_start(self.root, resource_id, start_id))
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs["umask"], 0o077)

    def _managed_receiver_fixture(
        self, *, bound: bool = False
    ) -> tuple[WorkflowFixture, Path, Binding, WorkerScope]:
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        if bound:
            from factory.adapters.acpx_adapter import install_connection

            fixture.fake_acp()
            install_connection(fixture.config, fixture.root, "zcode")
        graph = expand_intake_checks(fixture.g, fixture.config)
        frozen: LockedGraph = {
            **graph,
            "sources": {
                key: lock_source(fixture.root, item) for key, item in graph["sources"].items()
            },
        }
        checksum = graph_identity(frozen)
        state = fixture.ledger.init(graph, fixture.config, managed_intake_sha256=checksum)
        intake = FrozenIntake(
            proposal_id="e" * 64,
            graph=frozen,
            graph_sha256=checksum,
            policy_sha256="a" * 64,
            source_files={},
        )
        factory_id = self.registry.project_id(create=True)
        assert factory_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=state["run_id"]),
            resource_id="c" * 64,
            start_attempt_id="a" * 32,
        )
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(fixture.root),
            config_path=".factory/factory.yaml",
            mode="container",
            task=intake.proposal_id,
            intake=intake,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
            worker_scope=scope,
        )
        directory = self.root / "receiver"
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        atomic_json(
            directory / "start-receipt.json",
            StartReceipt(
                run_id=binding.run_id,
                resource_id=scope.resource_id,
                start_attempt_id=scope.start_attempt_id,
            ).model_dump(),
        )
        old = Process(pid=1234, started="original-runtime")
        atomic_json(directory / "receiver.pid", old.model_dump())
        return fixture, directory, binding, scope

    def test_managed_receiver_recovery_replays_same_pending_ticket_without_respawning(self) -> None:
        from factory.isolated_runs.receiver_lifecycle import start as run_receiver

        fixture, directory, binding, scope = self._managed_receiver_fixture()
        old = Process(pid=1234, started="original-runtime")
        atomic_json(
            directory / "recover-intent.json",
            RecoveryReceipt(scope=scope, state="requested", previous=old).model_dump(),
        )
        ticket = fixture.ledger.next_actions()["assignment_tickets"]["write-label"]
        lease_path = directory / "leases" / f"{ticket}.request"
        atomic_json(
            lease_path, Lease(run_id=binding.run_id, dispatch=ticket, pool="acpx").model_dump()
        )
        original = lease_path.read_bytes()
        rendezvous = Barrier(2, timeout=5)

        def recover_together() -> RecoveryReceipt:
            rendezvous.wait()
            return recover_managed_receiver(directory, scope)

        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch(
                "factory.isolated_runs.receiver_read.process_started",
                return_value="replacement-launcher",
            ),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            ThreadPoolExecutor(max_workers=2) as callers,
        ):
            spawn.return_value.pid = 5678
            attempts = [callers.submit(copy_context().run, recover_together) for _ in range(2)]
            first, second = (attempt.result(timeout=10) for attempt in attempts)
            self.assertEqual(first, second)
            self.assertEqual(first.previous, old)
            self.assertEqual(first.state, "requested")
            spawn.assert_called_once()
        self.assertEqual(lease_path.read_bytes(), original)
        self.assertEqual(fixture.ledger.next_actions()["assignment_tickets"]["write-label"], ticket)
        atomic_json(
            directory / "receiver.pid", Process(pid=5679, started="new-runtime").model_dump()
        )
        with patch("factory.isolated_runs.receiver_driver.start_pilot") as drive:
            run_receiver(directory, remote=True, expected_previous=old.model_dump_json())
        drive.assert_not_called()
        fixture.claim("write-label")
        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            self.assertRaisesRegex(Invalid, "requires confirmed cessation"),
        ):
            recover_managed_receiver(directory, scope)
        spawn.assert_not_called()

    def _interrupt_bound_worker(
        self,
        fixture: WorkflowFixture,
        *,
        before_interrupt: Callable[[AttemptAddress], None] | None = None,
    ) -> AttemptAddress:
        from factory.runtime.implement_runtime import _attempt_address, drive_pilot_attempt

        model = fixture.config["models"]["glm-5-3"]["id"]

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                if before_interrupt is not None:
                    before_interrupt(_attempt_address(fixture.ledger, "write-label"))
                raise RuntimeError("Runtime-only interruption")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(RuntimeError, "Runtime-only interruption"):
            drive_pilot_attempt(fixture.ledger, "write-label", run=transport)
        return _attempt_address(fixture.ledger, "write-label")

    def _submit_active_managed_run(self, binding: Binding, scope: WorkerScope) -> Run:
        run = self.request(1)
        return self.submit(
            run.model_copy(
                update={
                    "id": binding.run_id,
                    "request": Request(key=run.request.key, task=binding.task),
                    "intake": binding.intake,
                    "resource_id": scope.resource_id,
                    "start_attempt_id": scope.start_attempt_id,
                    "start_confirmed": True,
                    "prepared_at": 1.0,
                    "reserved": True,
                }
            )
        )

    def test_managed_recover_imports_original_bound_result_and_releases_once(self) -> None:
        from factory.runtime.transport.evidence import prompt_request

        fixture, directory, binding, scope = self._managed_receiver_fixture(bound=True)
        address = self._interrupt_bound_worker(fixture)
        state = fixture.ledger.read()
        request = prompt_request(state, address.dispatch_id)
        assert request is not None
        result = {
            "attempt": asdict(address),
            "step": "prompt",
            "exit_code": 0,
            "stdout": "original worker output",
            "stderr": "",
            "prompt_sha256": digest(Path(request["argv"][-1]).read_bytes()),
        }
        proof = "b" * 64
        supervisor = directory / "supervisor.sock", 0, {"factory_tool_enabled": False}
        run = self._submit_active_managed_run(binding, scope)
        resource = Container(run.id, scope.resource_id, "image", True, "running", None, False)
        environment = MagicMock(directory=directory)
        environment.reconcile.return_value = resource
        environment.binding.return_value = binding

        def exchange(
            current: Container, action: str, bound_scope: str, *, checkpoint: Callable[[], None]
        ) -> str:
            checkpoint()
            self.assertEqual((current, action), (resource, "managed-recover"))
            return recover_managed_receiver(
                directory, WorkerScope.model_validate_json(bound_scope)
            ).model_dump_json()

        environment.call.side_effect = exchange
        with (
            patch("factory.isolated_runs.diagnostics.Environment", return_value=environment),
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch(
                "factory.isolated_runs.receiver_prepare.bound_pilot_supervisor",
                return_value=supervisor,
            ),
            patch(
                "factory.isolated_runs.receiver_read.process_started",
                return_value="replacement-launcher",
            ),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            patch("factory.isolated_runs.linux_supervisor.supervisor_request") as prompt,
            patch("factory.runtime.implement_runtime.AcpxCessationObserver._request") as worker,
        ):
            unrelated = {**result, "attempt": {**asdict(address), "dispatch_id": "e" * 32}}
            for response in ({"state": "pending"}, {"state": "returned", "value": unrelated}):
                prompt.return_value = response
                with self.assertRaisesRegex(Invalid, "requires confirmed cessation"):
                    recover_run(self.root, self.registry, run)
                worker.assert_not_called()
                spawn.assert_not_called()
            prompt.return_value = {"state": "returned", "value": result}
            worker.side_effect = [None, {"proof_id": proof}, {"released": True}]
            with self.assertRaisesRegex(Invalid, "requires confirmed cessation"):
                recover_run(self.root, self.registry, run)
            spawn.assert_not_called()
            spawn.return_value.pid = 5678
            run = recover_run(self.root, self.registry, run)
            recover_run(self.root, self.registry, run)
            spawn.assert_called_once()
        self.assertEqual(
            [("receipt", address), ("receipt", address), ("release", address)],
            [entry.args for entry in worker.call_args_list],
        )
        self.assertTrue(
            all(
                call.args[2] == {"action": "result", "attempt": asdict(address), "step": "prompt"}
                for call in prompt.call_args_list
            )
        )
        final = fixture.ledger.read()
        self.assertEqual("blocked", final["nodes"][address.node_id]["status"])
        for event in ("transport_requested", "transport_returned"):
            self.assertEqual(
                1,
                sum(
                    row["event"] == event and row.get("operation") == "prompt"
                    for row in final["events"]
                ),
            )
        self.assertEqual(1, sum(row["event"] == "pilot_worker_stopped" for row in final["events"]))

    def test_managed_recover_stops_original_bound_create_before_prompt(self) -> None:
        from factory.runtime.transport.evidence import prompt_request

        fixture, directory, _, scope = self._managed_receiver_fixture(bound=True)
        ledger = fixture.ledger
        bind = ledger.bind

        def interrupt_after_bind(
            node_id: str, handle: str, model: str, *, expected_dispatch: str | None = None
        ) -> None:
            bind(node_id, handle, model, expected_dispatch=expected_dispatch)
            raise RuntimeError("Runtime-only interruption")

        with patch.object(ledger, "bind", side_effect=interrupt_after_bind):
            address = self._interrupt_bound_worker(fixture)
        original = ledger.read()
        self.assertEqual("running", original["nodes"][address.node_id]["status"])
        self.assertEqual(
            graph_identity([address.run_id, address.dispatch_id, "create"]),
            address.operation_key,
        )
        self.assertIsNone(prompt_request(original, address.dispatch_id))
        supervisor = directory / "supervisor.sock", 0, {"factory_tool_enabled": False}
        proof = "b" * 64
        foreign = CessationObservation(
            replace(address, operation_key="f" * 64), "effects_stopped", proof
        )

        def assert_recovery_holds() -> None:
            with self.assertRaisesRegex(Invalid, "requires confirmed cessation"):
                recover_managed_receiver(directory, scope)
            self.assertEqual(original["events"], ledger.read()["events"])
            self.assertFalse((directory / "recover-intent.json").exists())

        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch(
                "factory.isolated_runs.receiver_prepare.bound_pilot_supervisor",
                return_value=supervisor,
            ),
            patch(
                "factory.isolated_runs.receiver_read.process_started",
                return_value="replacement-launcher",
            ),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            patch("factory.isolated_runs.linux_supervisor.supervisor_request") as transport,
            patch("factory.runtime.implement_runtime.AcpxCessationObserver._request") as worker,
        ):
            worker.return_value = None
            assert_recovery_holds()
            with patch(
                "factory.runtime.implement_runtime.AcpxCessationObserver.observe",
                return_value=foreign,
            ):
                assert_recovery_holds()
            worker.assert_called_once_with("stop", address)
            worker.side_effect = [
                {"proof_id": proof},
                {"released": False},
                {"proof_id": proof},
                {"released": True},
            ]
            assert_recovery_holds()
            spawn.assert_not_called()
            spawn.return_value.pid = 5678
            receipt = recover_managed_receiver(directory, scope)
            self.assertEqual(receipt, recover_managed_receiver(directory, scope))
            spawn.assert_called_once()
            transport.assert_not_called()
        self.assertEqual(
            [(action, address) for action in ("stop", "stop", "release", "stop", "release")],
            [entry.args for entry in worker.call_args_list],
        )
        final = ledger.read()
        self.assertEqual(
            [row for row in original["events"] if row["event"] == "transport_requested"],
            [row for row in final["events"] if row["event"] == "transport_requested"],
        )
        self.assertEqual("blocked", final["nodes"][address.node_id]["status"])
        (stopped,) = [row for row in final["events"] if row["event"] == "pilot_worker_stopped"]
        self.assertEqual(address.operation_key, stopped["operation_key"])
        self.assertEqual(proof, stopped["evidence"])

    def test_managed_recovery_rechecks_owner_stop_after_receipt_read(self) -> None:
        fixture, directory, _, scope = self._managed_receiver_fixture(bound=True)
        self._interrupt_bound_worker(fixture)

        def owner_stop(*args: object) -> dict[str, str]:
            atomic_json(directory / "stop.json", {"reason": "Owner won the race"})
            return {"state": "pending"}

        supervisor = directory / "supervisor.sock", 0, {"factory_tool_enabled": False}
        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch(
                "factory.isolated_runs.receiver_prepare.bound_pilot_supervisor",
                return_value=supervisor,
            ),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            patch(
                "factory.isolated_runs.linux_supervisor.supervisor_request", side_effect=owner_stop
            ),
            self.assertRaisesRegex(Invalid, "Run was stopped"),
        ):
            recover_managed_receiver(directory, scope)
        spawn.assert_not_called()
        self.assertFalse((directory / "recover-intent.json").exists())

    def test_managed_recover_reconciles_registered_check_before_replacement(self) -> None:
        from factory.runtime.implement_runtime import record_pilot_cessation
        from factory.runtime.run_journal import RunJournal
        from factory.runtime.transitions import checks

        fixture, directory, _, scope = self._managed_receiver_fixture()
        ledger = fixture.ledger

        def bind(node_id: str) -> AttemptAddress:
            fixture.claim(node_id)
            state = ledger.read()
            dispatch = state["nodes"][node_id]["dispatch_id"]
            node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
            agent = agent_key(node)
            handle = f"{state['run_id']}-{agent}-e0"
            key = graph_identity([state["run_id"], dispatch, "create"])
            ledger.save(
                state,
                "transport_requested",
                node=node_id,
                dispatch_id=dispatch,
                operation="create",
                operation_key=key,
                session=handle,
            )
            profile = state["graph"]["agents"][agent]["profile"]
            model = state["config"]["models"][state["config"]["profiles"][profile]["model"]]["id"]
            ledger.bind(node_id, handle, model or "fixture")
            return AttemptAddress(state["run_id"], node_id, dispatch, key, handle, 0)

        author = bind("write-label")
        with ledger.locked():
            record_pilot_cessation(
                ledger,
                ledger.read(),
                CessationObservation(author, "effects_stopped", "c" * 64),
                stopped=False,
            )
        ledger.finish("write-label", fixture.report("write-label"))
        verification = "verify-label"
        actions = ledger.next_actions()
        self.assertNotIn(verification, actions["assignment_tickets"])
        ticket = actions["verification_tickets"][verification]

        reconcile = checks._reconcile_launch

        def interrupt_after_return(
            journal: RunJournal, execution: str, process: subprocess.Popen[bytes] | None
        ) -> Never:
            assert process is not None
            wait = process.wait

            def interrupt_wait() -> Never:
                wait()
                raise RuntimeError("Runtime exited before applying the check")

            with patch.object(process, "wait", side_effect=interrupt_wait):
                reconcile(journal, execution, process)
            raise AssertionError("Reconciliation did not wait for the check")

        with (
            patch.object(checks, "_reconcile_launch", side_effect=interrupt_after_return),
            self.assertRaisesRegex(RuntimeError, "Runtime exited"),
        ):
            ledger.verify(verification, ticket)
        (execution,) = ledger.active_commands(ledger.read())
        registered = ledger.read()["executions"][execution]
        self.assertEqual(ticket, registered["dispatch_id"])
        self.assertIn("owner", registered)
        self.assertIn("process_facts", registered)
        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch("factory.isolated_runs.receiver_prepare.bound_pilot_supervisor"),
            patch(
                "factory.isolated_runs.receiver_read.process_started",
                return_value="replacement-launcher",
            ),
            patch("factory.isolated_runs.receiver_lifecycle._spawn_receiver") as spawn,
            patch("factory.runtime.command_worker.launch") as repeat,
            patch("factory.runtime.command_worker.group_live", side_effect=[True, False]),
            patch(
                "factory.runtime.implement_runtime.AcpxCessationObserver._request",
                side_effect=AssertionError("Engine verification has no model worker"),
            ) as worker,
        ):
            with self.assertRaisesRegex(Invalid, "requires confirmed cessation"):
                recover_managed_receiver(directory, scope)
            self.assertIn(execution, ledger.active_commands(ledger.read()))
            worker.assert_not_called()
            spawn.assert_not_called()
            spawn.return_value.pid = 5678
            recover_managed_receiver(directory, scope)
            recover_managed_receiver(directory, scope)
            repeat.assert_not_called()
            spawn.assert_called_once()
            worker.assert_not_called()
        final = ledger.read()
        self.assertEqual(["PASS"], [row["status"] for row in final["executions"].values()])
        self.assertEqual(1, sum(row["event"] == "check_finished" for row in final["events"]))

    def test_managed_stop_waits_for_bound_cessation_and_retries_terminal_proof_cleanup(
        self,
    ) -> None:
        from factory.isolated_runs.receiver_lifecycle import stop
        from factory.runtime.implement_runtime import (
            issue_pilot_answer,
            open_pilot_question,
            record_pilot_answer,
        )

        fixture, directory, binding, scope = self._managed_receiver_fixture(bound=True)
        issued_answers: list[tuple[str, Path]] = []

        def issue_answer(address: AttemptAddress) -> None:
            question = open_pilot_question(
                fixture.ledger, address.node_id, address.dispatch_id, "Choose"
            )
            record_pilot_answer(
                fixture.ledger,
                question["id"],
                "owner-answer",
                "Continue",
                False,
                address.dispatch_id,
                address.generation,
            )
            issued = issue_pilot_answer(fixture.ledger, question["id"])
            assert issued is not None
            proof_path = Path(issued[1])
            self.addCleanup(proof_path.unlink, missing_ok=True)
            issued_answers.append((question["id"], proof_path))

        address = self._interrupt_bound_worker(fixture, before_interrupt=issue_answer)
        ((question_id, proof_path),) = issued_answers
        self.assertEqual("unknown", fixture.ledger.read()["nodes"][address.node_id]["status"])
        run = self._submit_active_managed_run(binding, scope)
        lease = Lease(run_id=run.id, dispatch=address.dispatch_id, pool="fixture")
        ticket = worker_ticket(scope, lease)
        self.assertTrue(self.registry.request_worker_slot(ticket, 1))
        assert address.handle is not None
        self.registry.confirm_worker_binding(
            ticket,
            WorkerBinding(
                node_id=address.node_id, handle=address.handle, generation=address.generation
            ),
        )
        for suffix in ("request", "granted"):
            atomic_json(directory / "leases" / f"{lease.dispatch}.{suffix}", lease.model_dump())
        reason = "Owner stops after Runtime exit"
        self.registry.stop(run.id, reason)
        stopping = self.registry.change(
            run.id, lambda current: current.transition("admitted").transition("stop")
        )
        source = FactSource(
            address=scope.address,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
        )
        position = self.registry.fact_checkpoint(source).next_fact
        host = Host(self.root)
        writer = fixture.root / "lib/example.dart"
        writer.chmod(0o660)
        proof = "b" * 64
        with (
            patch("factory.isolated_runs.receiver_read.process_status", return_value="exited"),
            patch("factory.isolated_runs.receiver_prepare.bound_pilot_supervisor"),
            patch("factory.runtime.implement_runtime.AcpxCessationObserver._request") as worker,
        ):
            worker.side_effect = [
                None,
                {"proof_id": proof, "kind": "not_created"},
                {"proof_id": proof},
                None,
                {"proof_id": proof},
                {"released": True},
            ]
            for _ in range(3):
                pending = stop(directory, reason, scope=scope)
                self.assertIsNone(pending.result)
                (unknown,) = pending.worker_evidence
                self.assertEqual("unknown", unknown.status)
                stopping, settled = host._record_stop_view(stopping, pending, scope)
                self.assertFalse(settled)
                self.assertTrue(proof_path.is_file())
                with database(self.root) as db:
                    self.assertEqual(
                        ("granted",), db.execute("SELECT status FROM worker_requests").fetchone()
                    )
            with (
                patch(
                    "factory.runtime.implement_runtime.cleanup_cancelled_answer_proofs",
                    side_effect=PermissionError("interrupted proof cleanup"),
                ),
                self.assertRaisesRegex(PermissionError, "interrupted proof cleanup"),
            ):
                stop(directory, reason, scope=scope)
            self.assertTrue(proof_path.is_file())
            terminal = stop(directory, reason, scope=scope)
            self.assertEqual(terminal, stop(directory, reason, scope=scope))
        self.assertEqual(
            [
                (action, address)
                for action in ("stop", "stop", "stop", "release", "stop", "release")
            ],
            [entry.args for entry in worker.call_args_list],
        )
        self.assertEqual(Result(outcome="cancelled", reason=reason), terminal.result)
        self.assertFalse(proof_path.exists())
        self.assertEqual(0, writer.stat().st_mode & 0o022)
        (evidence,) = terminal.worker_evidence
        self.assertEqual("effects_stopped", evidence.status)
        self.assertEqual(proof, evidence.proof_id)
        self.assertEqual(address.operation_key, evidence.operation_key)
        self.assertNotIn("facts", terminal.model_dump())
        sealed = fixture.ledger.read()
        self.assertEqual("archived", sealed["events"][-1]["event"])
        stopped, settled = host._record_stop_view(stopping, terminal, scope)
        self.assertTrue(settled)
        host._reconcile_worker_evidence(stopped, terminal)
        self.assertEqual(self.registry.fact_checkpoint(source).next_fact, position)
        self.assertFalse(
            any(
                fact.source_id.startswith("ledger:")
                for _, fact in saved_facts(self.registry, run.id)
            )
        )
        with database(self.root) as db:
            self.assertEqual(
                ("released",), db.execute("SELECT status FROM worker_requests").fetchone()
            )
        self.assertEqual(
            "unknown", fixture.ledger.read()["pilot_questions"][question_id]["delivery"]
        )

    def test_stop_reconciles_durable_ack_and_rejects_an_answer_never_recorded_by_runtime(
        self,
    ) -> None:
        run = self.submit(self.request(1))
        questions = tuple(
            PilotQuestionView(
                id=name,
                text="Choose",
                purpose="choice",
                dispatch_id=letter * 32,
                epoch=0,
                delivery="open",
            )
            for name, letter in (("acknowledged", "a"), ("unrecorded", "b"), ("unissued", "c"))
        )
        self.registry.change(
            run.id, lambda saved: saved.model_copy(update={"questions": questions})
        )
        accepted, unsent, unissued = [
            self.registry.record_answer(run.id, question.id, "Continue", False)
            for question in questions
        ]
        stopped = self.registry.stop(run.id, "Stop after one reply was acknowledged")
        observation = Observation(
            run_id=run.id,
            stop_applied=True,
            process="exited",
            questions=[
                questions[0].model_copy(
                    update={"delivery": "accepted", "command_id": accepted.command_id}
                ),
                questions[1],
                questions[2].model_copy(
                    update={"delivery": "saved", "command_id": unissued.command_id}
                ),
            ],
        )
        host = Host(self.root)
        host._reconcile_pilot_answers(stopped, observation)
        host._reconcile_pilot_answers(stopped, observation)
        self.assertEqual(
            self.registry.record_answer(run.id, accepted.question_id, "Continue", False).state,
            "accepted",
        )
        self.assertEqual(
            self.registry.record_answer(run.id, unsent.question_id, "Continue", False).state,
            "rejected",
        )
        self.assertEqual(
            self.registry.record_answer(run.id, unissued.question_id, "Continue", False).state,
            "rejected",
        )

    def test_closed_question_settles_only_an_unclaimed_answer_for_that_attempt(self) -> None:
        run, _, _ = self._started_worktree(2)
        question = PilotQuestionView(
            id="q", text="Choose", purpose="choice", dispatch_id="a" * 32, epoch=0, delivery="open"
        )
        run = self.registry.change(
            run.id, lambda current: current.model_copy(update={"questions": (question,)})
        )
        command = self.registry.record_answer(run.id, question.id, "Proceed", False)
        host = Host(self.root)
        closed = question.model_copy(update={"delivery": "closed"})
        observation = ObservationView(run_id=run.id, process="alive", questions=[closed])
        current = run.model_copy(update={"questions": (closed,)})
        self.assertFalse(
            host._command_due(
                current,
                _LiveRun(_binding_key(current)),
                {question.id: "recorded"},
                now=1,
                poll_due=True,
            )
        )
        host._reconcile_pilot_answers(
            run,
            observation.model_copy(update={"questions": [closed.model_copy(update={"epoch": 1})]}),
        )
        self.assertEqual(self.registry.pending_answers(run.id), [command])
        host._reconcile_pilot_answers(run, observation)
        self.assertEqual(
            self.registry.record_answer(run.id, question.id, "Proceed", False).state, "rejected"
        )

    @unittest.skipUnless(os.name == "posix", "Installed copy reservations require POSIX")
    def test_installed_answer_stays_queued_until_the_receiver_can_write(self) -> None:
        git(self.root, "init", "-q", "-b", "main")
        grant = CopyGrant(checkout=physical_checkout(self.root), token="c" * 64)
        question = PilotQuestionView(
            id="q", text="Choose", purpose="choice", dispatch_id="a" * 32, epoch=0, delivery="open"
        )
        run = self.submit(
            self.request(2)
            .transition("admitted", reserved=True, resource_id=str(self.root), copy_grant=grant)
            .transition("ready", prepared_at=1.0)
            .transition("started", started_at=2.0, start_attempt_id="e" * 32, questions=(question,))
        )
        factory_id = self.registry.project_id()
        assert factory_id is not None and run.start_attempt_id is not None
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=str(self.root),
            start_attempt_id=run.start_attempt_id,
        )
        binding = Binding(
            run_id=run.id,
            workspace=str(self.root),
            config_path=run.config_path,
            mode="worktree",
            task="factory-pilot:sha256:" + "b" * 64,
            pilot_bundle_sha256="b" * 64,
            copy_token=grant.token,
            local_generation="f" * 64,
            worker_scope=scope,
        )
        command = self.registry.record_answer(run.id, question.id, "Proceed", False)
        directory = self.root / "receiver"
        directory.mkdir()
        environment = MagicMock(directory=directory)
        environment.call.side_effect = TimeoutError
        host = Host(self.root)
        with (
            patch.object(host, "_runtime_scope", return_value=scope),
            self.assertRaises(TimeoutError),
        ):
            host.apply_managed_answers(run, environment, self.root, fence_delivery=True)
        self.assertEqual(self.registry.pending_answers(run.id), [command])

        with (
            patch.object(receiver_commands, "read_binding", return_value=binding),
            patch.object(receiver_commands, "Ledger") as constructor,
            patch.object(receiver_read, "validate_pilot_journal"),
            patch.object(
                receiver_commands, "record_pilot_answer_locked", side_effect=TimeoutError
            ) as save,
        ):
            ledger = constructor.return_value
            ledger.root = self.root
            with self.assertRaisesRegex(Invalid, "Wrong answer binding"):
                receiver_commands.managed_answer(directory, scope, command)
            ledger.locked.side_effect = TimeoutError
            deliver = partial(
                receiver_commands.managed_answer, directory, scope, installed=(run, binding)
            )
            with self.assertRaises(TimeoutError):
                deliver(command)
            self.assertEqual(self.registry.pending_answers(run.id), [command])
            save.assert_not_called()

            ledger.locked.side_effect = None
            with self.assertRaisesRegex(Invalid, "reservation is missing"):
                deliver(command)
            self.assertEqual(self.registry.pending_answers(run.id), [command])
            save.assert_not_called()
            self.assertTrue(grant.acquire())
            ledger.read.reset_mock()
            with self.assertRaises(TimeoutError):
                deliver(command)
            ledger.read.assert_called_once()
            self.assertFalse(self.registry.pending_answers(run.id))
            [unknown] = self.registry.pending_answers(run.id, include_unknown=True)
            self.assertEqual(unknown, command.model_copy(update={"state": "unknown"}))
            # A stale observation of a closed question cannot reject a concurrent claim.
            self.registry.answer_outcome(run.id, command, "rejected", only_if_recorded=True)
            self.assertEqual(self.registry.pending_answers(run.id, include_unknown=True), [unknown])
            for replay in (command, unknown):
                with self.assertRaises(StaleCheckpoint):
                    deliver(replay)
            save.assert_called_once()

    def test_managed_docker_answer_text_crosses_only_a_private_run_file(self) -> None:
        run = self.submit(self.request(1))
        self.registry.admit(lambda _: 1)
        factory_id = self.registry.project_id()
        assert factory_id is not None
        resource = Container(run.id, "1" * 64, "image", True, "running", None, False)
        scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=resource.id,
            start_attempt_id="e" * 32,
        )
        question = PilotQuestionView(
            id="q",
            text="Choose",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=0,
            delivery="open",
        )
        pinned = self.registry.change(
            run.id,
            lambda saved: saved.model_copy(
                update={
                    "questions": (question,),
                    "resource_id": resource.id,
                    "start_attempt_id": scope.start_attempt_id,
                }
            ),
        )
        command = self.registry.record_answer(run.id, "q", "Owner private text", False)
        directory = self.root / "receiver"
        binding = Binding(
            run_id=run.id,
            workspace=str(self.root),
            config_path=run.config_path,
            mode="container",
            task="fixture",
            worker_scope=scope,
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        payload = directory / f"answer-command-{command.command_id}.json"

        def exchange(
            resource_arg: Container,
            action: str,
            bound: str,
            identifier: str,
            *,
            checkpoint: Callable[[], None],
        ) -> str:
            checkpoint()
            self.assertEqual((resource_arg, action), (resource, "managed-answer"))
            self.assertEqual(self.registry.pending_answers(run.id), [])
            [dispatched] = self.registry.pending_answers(run.id, include_unknown=True)
            self.assertEqual(dispatched.state, "unknown")
            self.assertEqual(WorkerScope.model_validate_json(bound), scope)
            self.assertEqual(identifier, command.command_id)
            self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o600)
            self.assertEqual(json.loads(payload.read_bytes())["answer"], "Owner private text")
            return json.dumps({"command_id": identifier, "state": "unknown"})

        environment = MagicMock(directory=directory)
        environment.call.side_effect = exchange
        Host(self.root).apply_managed_answers(pinned, environment, resource, fence_delivery=True)
        self.assertFalse(payload.exists())
        [answer] = self.registry.pending_answers(run.id, include_unknown=True)
        self.assertEqual(answer.state, "unknown")

    def test_host_status_retains_the_original_ticket_and_acknowledged_answer(self) -> None:
        run = self.submit(self.request(1))
        reply = Answer(question="previous-question", text="Proceed")
        progress = JournalStatus(
            revision=3,
            status="active",
            nodes={"write": NodeStatus(status="running", attempt=1, dispatch_id="a" * 32)},
            answers={reply.question: reply.text},
        )
        run = self.registry.change(
            run.id, lambda current: current.model_copy(update={"answer": reply})
        )
        Host(self.root).apply_view(run, Observation(process="alive", journal_status=progress))
        saved = Registry(self.root).get(run.id)
        self.assertEqual(saved.public(detail=True)["journal_status"], progress.model_dump())
        self.assertEqual(saved.public(detail=True)["answer"], reply.model_dump())
        summary = saved.public()["journal_status"]
        assert isinstance(summary, dict)
        self.assertNotIn("answers", summary)
        self.assertNotIn("answer", saved.public())

    def test_dependency_blocks_only_that_request_and_uses_pinned_accepted_sha(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        unrelated = self.submit(self.request(3))
        for _ in range(3):
            self.registry.admit(lambda _config: 2)
        self.assertFalse(self.registry.get(child.id).reserved)
        self.assertTrue(self.registry.get(unrelated.id).reserved)
        parent = self.registry.change(
            parent.id,
            lambda run: run.model_copy(
                update={
                    "reserved": False,
                    "finished_at": 4.0,
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                }
            ),
        )
        self.registry.admit(lambda _config: 2)
        self.assertFalse(self.registry.get(child.id).reserved)
        self.assertIn("no accepted result receipt", self.registry.get(child.id).reason or "")
        receipt = bind_fixture_receipt(self.root, parent)
        self.registry.admit(lambda _config: 2)
        self.assertFalse(self.registry.get(child.id).reserved)
        self.assertIn("custody was not verified", self.registry.get(child.id).reason or "")
        checked: list[str] = []

        def verify(candidate: Run) -> None:
            assert candidate.predecessor == parent.id
            assert candidate.predecessor_result_id == receipt.result_id
            assert (
                candidate.base is not None and candidate.base.commit == receipt.result.accepted_sha
            )
            checked.append(candidate.id)

        with patch.object(registry_module, "verify_accepted_ref") as ref:
            self.registry.admit(lambda _config: 2, verify_predecessor=verify)
        ref.assert_called_once_with(self.root, parent.id, ACCEPTED)
        self.assertEqual(checked, [child.id])
        admitted = self.registry.get(child.id)
        self.assertTrue(admitted.reserved)
        self.assertIsNotNone(admitted.base)
        assert admitted.base is not None
        self.assertEqual(admitted.base.commit, ACCEPTED)
        self.assertEqual(admitted.predecessor_result_id, receipt.result_id)

    def test_retarget_cannot_reuse_a_predecessor_verification_for_the_same_commit(self) -> None:
        original = self.submit(self.request(1))
        replacement = self.submit(self.request(3))
        receipts = []
        for parent in (original, replacement):
            completed = self.registry.change(
                parent.id,
                lambda state: state.model_copy(
                    update={
                        "finished_at": 4.0,
                        "result": Result(
                            outcome="completed", reason="accepted", accepted_sha=ACCEPTED
                        ),
                    }
                ),
            )
            receipts.append(bind_fixture_receipt(self.root, completed))
        child = self.submit(self.request(2, predecessor=original.id))

        def retarget(_run: Run) -> int:
            self.registry.retarget(child.id, replacement.id)
            return 1

        def verify_original(candidate: Run) -> None:
            assert candidate.predecessor == original.id
            assert candidate.predecessor_result_id == receipts[0].result_id

        self.registry.admit(retarget, verify_predecessor=verify_original)
        new = self.registry.get(child.id)
        self.assertFalse(new.reserved)
        self.assertEqual(new.predecessor, replacement.id)

        def verify_replacement(candidate: Run) -> None:
            assert candidate.predecessor == replacement.id
            assert candidate.predecessor_result_id == receipts[1].result_id

        with patch.object(registry_module, "verify_accepted_ref"):
            self.registry.admit(lambda _run: 1, verify_predecessor=verify_replacement)
        self.assertEqual(self.registry.get(child.id).predecessor_result_id, receipts[1].result_id)

    def test_queue_cancel_and_retarget_cycle_leave_no_environment(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        grandchild = self.submit(self.request(3, predecessor=child.id))
        with self.assertRaisesRegex(Invalid, "cycle"):
            self.registry.retarget(child.id, grandchild.id)
        cancelled = self.registry.stop(child.id, "owner stop")
        self.assertEqual(self.registry.stop(child.id, "repeat"), cancelled)
        self.assertEqual(cancelled.result, Result(outcome="cancelled", reason="owner stop"))
        self.assertFalse(cancelled.reserved)
        self.assertIsNone(cancelled.resource_id)

    def test_worker_limits_are_shared_per_pool_and_do_not_overbook_on_retry(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        native_one = Lease(run_id=one.id, dispatch="c" * 32, pool="native")
        native_two = Lease(run_id=two.id, dispatch="d" * 32, pool="native")
        acp_two = Lease(run_id=two.id, dispatch="e" * 32, pool="acpx:remote")
        self.assertTrue(self.registry.worker_lease(native_one, 1))
        registry = Registry(self.root)
        self.assertTrue(registry.worker_lease(native_one, 1))
        self.assertFalse(registry.worker_lease(native_two, 1))
        self.assertTrue(registry.worker_lease(acp_two, 1))
        registry.release_workers(one.id, [native_one.dispatch])
        self.assertFalse(registry.worker_lease(native_one, 1))
        self.assertTrue(registry.worker_lease(native_two, 1))

    def test_stop_retires_waiting_worker_without_releasing_granted_assignment(self) -> None:
        first, cancelled, later = [self.submit(self.request(number)) for number in (1, 2, 3)]
        self.registry.admit(lambda _: 3)
        first_request = Lease(run_id=first.id, dispatch="a" * 32, pool="native")
        waiting = Lease(run_id=cancelled.id, dispatch="b" * 32, pool="native")
        next_request = Lease(run_id=later.id, dispatch="c" * 32, pool="native")
        already_granted = Lease(run_id=cancelled.id, dispatch="d" * 32, pool="acpx:other")
        self.assertTrue(self.registry.worker_lease(first_request, 1))
        self.assertFalse(self.registry.worker_lease(waiting, 1))
        self.assertTrue(self.registry.worker_lease(already_granted, 1))
        self.registry.stop(cancelled.id, "owner stop")
        self.registry.release_workers(first.id, [first_request.dispatch])
        registry = Registry(self.root)
        self.assertTrue(registry.worker_lease(next_request, 1))
        with database(self.root) as db:
            statuses = dict(db.execute("SELECT dispatch_id, status FROM worker_requests"))
        self.assertEqual(statuses[waiting.dispatch], "released")
        self.assertEqual(statuses[already_granted.dispatch], "granted")

    def test_shared_preview_reuses_only_identical_controlling_yaml_within_one_turn(self) -> None:
        shared = WorkflowFixture(self.addCleanup, programmatic=True)
        shared.parallel_graph()
        selected = shared.root / ".factory/factory.yaml"
        selected.parent.mkdir(exist_ok=True)
        raw = Path(shared.config["_path"]).read_bytes()
        selected.write_bytes(raw)
        registry = Registry(shared.root)
        run = self.request(2)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.stop(run.id, "cancel before start")
        shared.init()
        with patch.object(
            workflow_config, "worker_limits", wraps=workflow_config.worker_limits
        ) as parsed:
            view = shared.ledger.next_actions()
            self.assertEqual(len(view["runnable"]), 8)
            parsed.assert_called_once()
            self.assertEqual(shared.ledger.next_actions(), view)
            self.assertEqual(parsed.call_count, 2)

        available = shared.ledger.worker_pool_available
        reads = 0

        def change_between_checks(pool: str, profile_limit: int, dispatch: str) -> bool:
            nonlocal reads
            reads += 1
            if reads == 2:
                selected.write_bytes(raw + b"\nnative: {}\n")
            if reads == 3:
                selected.write_bytes(raw)
            return available(pool, profile_limit, dispatch)

        with patch.object(shared.ledger, "worker_pool_available", change_between_checks):
            changed = shared.ledger.next_actions()
        self.assertEqual(reads, 8)
        (blocked,) = set(view["runnable"]) - set(changed["runnable"])
        self.assertIn("duplicate/invalid YAML key", changed["blockers"][blocked])
        self.assertEqual(shared.ledger.next_actions(), view)

    def test_shared_claim_cannot_overtake_isolated_lease_after_preview(self) -> None:
        shared = WorkflowFixture(self.addCleanup, programmatic=True)
        shared.config["_limits"]["native"] = 2
        shared.init()
        selected = shared.ledger.root / ".factory/factory.yaml"
        selected.parent.mkdir(exist_ok=True)
        policy = yaml.safe_load(Path(shared.config["_path"]).read_text(encoding="utf-8"))
        policy["native"]["max_parallel_agents"] = 1
        selected.write_text(yaml.safe_dump(policy), encoding="utf-8")
        registry = Registry(shared.ledger.root)
        run = self.request(1)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.admit(lambda _config: 1)
        lease = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        next_lease = Lease(run_id=run.id, dispatch="c" * 32, pool="native")
        available = shared.ledger.worker_pool_available

        def grant_between_preview_and_save(pool: str, profile_limit: int, dispatch: str) -> bool:
            allowed = available(pool, profile_limit, dispatch)
            self.assertTrue(registry.worker_lease(lease, 1))
            return allowed

        with (
            patch.object(shared.ledger, "worker_pool_available", grant_between_preview_and_save),
            self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"),
        ):
            shared.claim("write-label")
        self.assertEqual(shared.ledger.read()["nodes"]["write-label"]["status"], "pending")
        self.assertFalse(available("native", 2, next_lease.dispatch))
        registry.release_workers(run.id, [lease.dispatch])
        shared.claim("write-label")
        self.assertFalse(available("native", 2, next_lease.dispatch))
        self.assertFalse(registry.worker_lease(next_lease, 1))

    def _full_pool(
        self, fixture: WorkflowFixture | None = None, limit: int = 1
    ) -> tuple[WorkflowFixture, Registry, Lease, Lease]:
        shared = fixture or WorkflowFixture(self.addCleanup, programmatic=True)
        shared.init()
        root = shared.ledger.root
        selected = root / ".factory/factory.yaml"
        policy = yaml.safe_load(Path(shared.config["_path"]).read_text(encoding="utf-8"))
        policy["native"]["max_parallel_agents"] = limit
        selected.write_text(yaml.safe_dump(policy), encoding="utf-8")
        registry = Registry(root)
        run = self.request(1)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.admit(lambda _: 1)
        active = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        newcomer = Lease(run_id=run.id, dispatch="c" * 32, pool="native")
        self.assertTrue(registry.worker_lease(active, limit))
        return shared, registry, active, newcomer

    def test_shared_preview_respects_ticket_and_fifo_before_and_after_grant(self) -> None:
        shared = WorkflowFixture(self.addCleanup, programmatic=True)
        shared.parallel_graph()
        _, registry, active, newcomer = self._full_pool(shared)
        with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
            shared.claim("worker1")
        registry.release_workers(active.run_id, [active.dispatch])
        for granted in (False, True):
            if granted:
                self.assertFalse(registry.worker_lease(newcomer, 1))
            view = shared.ledger.next_actions()
            self.assertIn("worker1", view["runnable"])
            self.assertNotIn("worker0", view["runnable"])
            self.assertEqual("QUEUED_CAPACITY", view["blockers"]["worker0"])
            with database(shared.root) as db:
                actual = db.execute(
                    "SELECT status FROM worker_requests WHERE source='shared'"
                ).fetchall()
            self.assertEqual(actual, [("granted" if granted else "waiting",)])
        shared.claim("worker1")
        self.assertEqual(shared.ledger.read()["nodes"]["worker1"]["status"], "reserved")

    def test_shared_slot_settlement_yields_only_for_conflicting_attempts(self) -> None:
        for writers in (True, False):
            with self.subTest(writers=writers):
                shared = WorkflowFixture(self.addCleanup, programmatic=True)
                shared.parallel_graph()
                if not writers:
                    for node in shared.g["nodes"]:
                        node["owns"] = []
                _, registry, active, newcomer = self._full_pool(shared, limit=2)
                second = active.model_copy(update={"dispatch": "d" * 32})
                self.assertTrue(registry.worker_lease(second, 2))
                tickets = shared.ledger.next_actions()["assignment_tickets"]
                for node_id in ("worker0", "worker1"):
                    with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                        shared.claim(node_id)
                registry.release_workers(active.run_id, [active.dispatch, second.dispatch])
                shared.claim("worker0")
                with database(shared.root) as db:
                    request = db.execute(
                        "SELECT seq,status,ready FROM worker_requests WHERE dispatch_id=?",
                        (tickets["worker1"],),
                    ).fetchone()
                self.assertEqual(request[1:], ("waiting", 0) if writers else ("granted", 1))
                self.assertEqual(registry.worker_lease(newcomer, 2), writers)
                if writers:
                    shared.ledger.unknown("worker0", "No delivery confirmation")
                    with self.assertRaisesRegex(Invalid, "QUEUED_COPY"):
                        shared.claim("worker1")
                    shared.ledger.resolve("worker0", "blocked", "Confirmed not delivered")
                shared.claim("worker1")
                with database(shared.root) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT seq,status FROM worker_requests WHERE dispatch_id=?",
                            (tickets["worker1"],),
                        ).fetchone(),
                        (request[0], "attached"),
                    )

    def test_retry_pauses_queued_successor_until_dependency_is_reaccepted(self) -> None:
        def request(root: Path, ticket: str) -> tuple[int, str, int]:
            with database(root) as db:
                seq, status, ready = db.execute(
                    "SELECT seq,status,ready FROM worker_requests WHERE dispatch_id=?",
                    (ticket,),
                ).fetchone()
                return seq, status, ready

        for granted in (False, True):
            with self.subTest(granted=granted):
                shared = WorkflowFixture(self.addCleanup)
                shared.batch()
                _, registry, active, newcomer = self._full_pool(shared)
                registry.release_workers(active.run_id, [active.dispatch])
                shared.complete()
                self.assertTrue(registry.worker_lease(newcomer, 1))
                ticket = shared.ledger.next_actions()["assignment_tickets"]["write-second"]

                with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                    shared.claim("write-second")
                if granted:
                    registry.release_workers(newcomer.run_id, [newcomer.dispatch])
                    other = active.model_copy(update={"dispatch": "d" * 32})
                    self.assertFalse(registry.worker_lease(other, 1))
                seq, status, ready = request(shared.root, ticket)
                self.assertEqual((status, ready), ("granted" if granted else "waiting", 1))
                shared.ledger.retry("write-label", "recovery", "retry predecessor", "terminal")
                self.assertEqual(request(shared.root, ticket), (seq, "waiting", 0))
                if granted:
                    registry.release_workers(other.run_id, [other.dispatch])
                else:
                    registry.release_workers(newcomer.run_id, [newcomer.dispatch])
                self.assertIn("write-label", shared.ledger.next_actions()["runnable"])
                shared.complete()
                shared.claim("write-second")
                self.assertEqual(request(shared.root, ticket), (seq, "attached", 1))

    def test_revision_ends_the_wait_for_a_superseded_ticket(self) -> None:
        shared, _, _, _ = self._full_pool()
        with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
            shared.claim("write-label")
        graph = shared.ledger.read()["graph"]
        graph["tasks"]["label"]["scope"].append("lib/new.txt")
        shared.ledger.revise(graph, "discovered another generated file")
        with database(shared.root) as db:
            status, ready, queued, released = db.execute(
                "SELECT status, ready, requested_at, released_at FROM worker_requests WHERE source='shared'"
            ).fetchone()
        self.assertEqual((status, ready), ("released", 0))
        self.assertGreaterEqual(released, queued)

    def test_archiving_retires_queued_shared_claims_before_cleanup(self) -> None:
        for granted in (False, True):
            with self.subTest(granted=granted):
                shared, registry, active, newcomer = self._full_pool()
                with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                    shared.claim("write-label")
                if granted:
                    registry.release_workers(active.run_id, [active.dispatch])
                    self.assertFalse(registry.worker_lease(newcomer, 1))
                    with (
                        patch(
                            "factory.database.sqlite.sqlite_history_repository.confirmed_files",
                            side_effect=Invalid("Archive interrupted"),
                        ),
                        self.assertRaisesRegex(Invalid, "Archive interrupted"),
                    ):
                        shared.ledger.archive("cancelled", "Owner stopped pending work")
                    self.assertFalse(registry.worker_lease(newcomer, 1))
                shared.ledger.archive("cancelled", "Owner stopped pending work")
                if not granted:
                    self.assertFalse(registry.worker_lease(newcomer, 1))
                    registry.release_workers(active.run_id, [active.dispatch])
                self.assertTrue(registry.worker_lease(newcomer, 1))

    def test_shared_cli_can_join_an_already_full_pool_without_dispatching(self) -> None:
        shared, registry, active, newcomer = self._full_pool()
        root = shared.ledger.root
        args = ["workflow", "--workspace", str(root)]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*args, "status", "--json"]), 0)
        status = json.loads(output.getvalue())["result"]
        node = "write-label"
        ticket = status["assignment_tickets"][node]
        self.assertNotIn(node, status["runnable"])
        self.assertEqual(status["blockers"][node], "QUEUED_CAPACITY")
        with database(root) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT status FROM worker_requests WHERE dispatch_id=?", (ticket,)
                ).fetchone()
            )
        claim = [*args, "claim", node, "--ticket", ticket, "--json"]
        with redirect_stdout(io.StringIO()):
            self.assertNotEqual(main(claim), 0)
        self.assertEqual(shared.ledger.read()["nodes"][node]["status"], "pending")
        with database(root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT status FROM worker_requests WHERE dispatch_id=?", (ticket,)
                ).fetchone(),
                ("waiting",),
            )
        registry.release_workers(active.run_id, [active.dispatch])
        self.assertFalse(registry.worker_lease(newcomer, 1))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(claim), 0)
        self.assertEqual(shared.ledger.read()["nodes"][node]["dispatch_id"], ticket)

    def test_review_worker_holds_the_same_pool_until_a_terminal_observation(self) -> None:
        owner, neighbor = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        review_id = "code-review-" + "a" * 28
        review_worker = Lease(
            run_id=owner.id, dispatch="b" * 32, pool="native", review_id=review_id
        )
        next_worker = Lease(run_id=neighbor.id, dispatch="c" * 32, pool="native")
        binding = Binding(
            run_id=owner.id,
            workspace=str(self.root),
            config_path=".factory/factory.yaml",
            task="task",
            mode="container",
        )
        control = self.root / "control"
        leases = control / "leases"
        leases.mkdir(parents=True)
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        for suffix in ("request", "granted"):
            (leases / f"{review_worker.dispatch}.{suffix}").write_text(
                review_worker.model_dump_json(), encoding="utf-8"
            )
        attempt = Attempt(
            role="reviewer", node="reviewer", dispatch=review_worker.dispatch, number=1
        )
        repository = current_database().processes
        review = repository.create(
            self.root,
            ProcessRun(
                run_id=review_id,
                process="code-review",
                subject={},
                definitions={},
                handlers={},
                state=ProcessState(phase="review", attempts={"reviewer": [attempt]}),
                revision=0,
            ),
        )
        self.assertTrue(self.registry.worker_lease(review_worker, 1))
        self.assertFalse(self.registry.worker_lease(next_worker, 1))
        requests = observation_process(control, binding).requests
        self.assertEqual(settled_review_workers(control, binding, requests), [])
        review.state.attempts["reviewer"][0].status = "done"
        repository.save(self.root, review, "receipt", "submit", "finished", {})
        settled = settled_review_workers(control, binding, requests)
        self.assertEqual(settled, [review_worker.dispatch])
        self.registry.release_workers(owner.id, settled)
        self.assertTrue(self.registry.worker_lease(next_worker, 1))

    def test_admission_follows_the_definition_pinned_to_each_request(self) -> None:
        first = self.submit(self.request(1))
        revised = GRAPH.replace("admitted, target: prepare", "admitted, target: preflight")
        revised = revised.replace("  prepare:\n", "  preflight:\n")
        second = self.submit(
            self.request(2).model_copy(
                update={"definition": revised, "definition_sha256": digest(revised.encode())}
            )
        )
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        snapshots = Registry(self.root)
        self.assertEqual(snapshots.get(first.id).stage, "prepare")
        self.assertEqual(snapshots.get(second.id).stage, "preflight")
        self.assertEqual(snapshots.get(second.id).operation, "preparation")

    def test_requested_publication_survives_slot_release_and_registry_reopen(self) -> None:
        original = self.request(1)
        destination = BranchDelivery(branch="feature/fixture")
        request = original.request.model_copy(update={"delivery": destination})
        run = self.submit(original.model_copy(update={"request": request}))
        self.assertFalse(self.registry.pending_publication())
        accepted = self.registry.change(
            run.id,
            lambda record: record.model_copy(
                update={
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                    "archive": "archive",
                    "reserved": True,
                    "stage": "finalize",
                }
            ),
        )
        bind_fixture_receipt(self.root, accepted)
        self.registry.finalize(run.id)
        registry = Registry(self.root)
        self.assertEqual(registry.pending_publication()[0].request.delivery, destination)
        with patch.object(registry_module, "database", wraps=database) as opened:
            active, publications = registry.poll(reserved_only=False, include_publications=True)
            opened.assert_called_once()
        self.assertEqual(active, [])
        self.assertEqual(publications, registry.pending_publication())
        self.assertFalse(registry.get(run.id).reserved)
        registry.change(
            run.id, lambda record: record.model_copy(update={"requested_delivery_done": True})
        )
        self.assertFalse(registry.pending_publication())
        self.assertEqual(registry.poll(reserved_only=False, include_publications=True), ([], []))
