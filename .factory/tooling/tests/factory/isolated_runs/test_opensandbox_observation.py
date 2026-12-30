"""Project fresh, safe facts from receiver receipts without creating a journal."""

import asyncio
import io
import json
import os
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, chdir, closing, contextmanager
from contextvars import copy_context
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import FACT_FRAME_BYTES, FactPage, FactSource, LedgerFact, RunAddress
from factory.database.sqlite import (
    isolated_run_history,
    sqlite_history_repository,
    sqlite_run_repository,
    workflow_db,
)
from factory.database.sqlite.layout import observation_snapshot
from factory.environment import settings, use_environment
from factory.isolated_runs import observation_reader, observation_transport, receiver_read
from factory.isolated_runs.binding import CONTROL, Binding, read_binding, request_worker
from factory.isolated_runs.contracts import ClosedReadBudget, JournalStatus
from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    End,
    EndFrame,
    ObservationDecoder,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
    PageFrame,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
    parse_observation_request,
)
from factory.isolated_runs.opensandbox import OpenSandboxAdapter
from factory.isolated_runs.opensandbox_contracts import SandboxResource
from factory.isolated_runs.receiver_read import (
    observe,
    observe_view,
    project_fact_page,
    project_fact_slice,
    project_ledger_fact,
)
from factory.isolated_runs.receiver_records import ObservationView, Process, RoleRoute, StartReceipt
from factory.paths import TOOLING_ROOT
from factory.review import review_run
from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.run_repository import ObservationSlice
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_core import Invalid, atomic_json
from tests.factory.runtime.workflow_fixture import WorkflowFixture

_RUN = "run-123456789abc"
_NODE = "check-node"
_DISPATCH = "1" * 32
_EXECUTION = "2" * 64
_INTENT_ONLY = "3" * 64
_HANDLE = "private-session-handle"
_WIRE_SESSION = "wire-session"
_PROMPT = {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "session/prompt",
    "params": {"sessionId": _WIRE_SESSION},
}
_RESULT = {"jsonrpc": "2.0", "id": 7, "result": {"stopReason": "end_turn"}}


def _retry(retry: object, *, session: str = _WIRE_SESSION) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session,
            "update": {
                "sessionUpdate": "session_info_update",
                "_meta": {"opencode/retry": retry},
            },
        },
    }


_PAUSE = _retry({"error": {"type": "provider.rate-limit"}})
_CLEAR = _retry(None)


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("execution", "running", "exit_code", "verified"),
    [
        ("original", False, 0, True),
        ("replacement", False, 0, False),
        ("original", True, None, False),
        ("original", False, 137, False),
    ],
)
def test_terminal_retirement_uses_only_exact_bounded_command_status(
    execution: str, running: bool, exit_code: int | None, verified: bool
) -> None:
    adapter = OpenSandboxAdapter(
        endpoint="https://fixture.invalid",
        api_key="fixture-only",
        tls=ssl.create_default_context(),
        project_id="fixture-project",
    )
    resource = SandboxResource(id="fixture-remote", run_id=_RUN, image="fixture")
    status = SimpleNamespace(id=execution, running=running, exit_code=exit_code)
    command = SimpleNamespace(
        get_command_status=AsyncMock(return_value=status), interrupt=AsyncMock()
    )
    transport = SimpleNamespace(observation_execution=None)

    @asynccontextmanager
    async def scoped(
        owner: SandboxResource, _deadline: float
    ) -> AsyncIterator[tuple[object, object]]:
        assert owner == resource
        yield SimpleNamespace(commands=command), transport

    with patch.object(adapter, "_scoped_receiver", side_effect=scoped):
        assert (
            asyncio.run(
                adapter.confirm_supervised_command_exit(
                    resource, "original", deadline=time.monotonic() + 1
                )
            )
            is verified
        )
    assert transport.observation_execution == "original"
    command.get_command_status.assert_awaited_once_with("original")
    command.interrupt.assert_not_called()


@pytest.mark.level("integration")
def test_live_retirement_waits_for_exact_supervised_status_without_interrupting() -> None:
    adapter = OpenSandboxAdapter(
        endpoint="https://fixture.invalid",
        api_key="fixture-only",
        tls=ssl.create_default_context(),
        project_id="fixture-project",
    )
    resource = SandboxResource(id="fixture-remote", run_id=_RUN, image="fixture")
    statuses = [
        SimpleNamespace(id="original", running=True, exit_code=None),
        SimpleNamespace(id="original", running=False, exit_code=77),
    ]
    command = SimpleNamespace(
        get_command_status=AsyncMock(side_effect=statuses), interrupt=AsyncMock()
    )

    @asynccontextmanager
    async def scoped(
        owner: SandboxResource, _deadline: float
    ) -> AsyncIterator[tuple[object, object]]:
        assert owner == resource
        yield SimpleNamespace(commands=command), SimpleNamespace(observation_execution=None)

    with patch.object(adapter, "_scoped_receiver", side_effect=scoped):
        assert asyncio.run(
            adapter.confirm_supervised_command_exit(
                resource, "original", deadline=time.monotonic() + 1, wait=True
            )
        )
    assert [call.args for call in command.get_command_status.await_args_list] == [
        ("original",),
        ("original",),
    ]
    command.interrupt.assert_not_called()


class _ObservationClock:
    now = 1.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.level("integration")
class ObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        binding = Binding(
            run_id=_RUN,
            workspace=str(self.directory),
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id="sandbox-fixture",
        )
        atomic_json(self.directory / "start.json", binding.model_dump())

    def _state(
        self,
        *,
        requested_model: str = "gpt-requested",
        confirmed_model: str = "gpt-confirmed",
        harness: str = "codex",
    ) -> dict[str, object]:
        command = {
            "run_id": _RUN,
            "node_id": _NODE,
            "dispatch_id": _DISPATCH,
            "status": "RUNNING",
            "started_at": 13.0,
            "spec": {
                "id": "lint-app",
                "kind": "static",
                "execution": {
                    "argv": ["private-argv", "/private/host-path"],
                    "timeout_seconds": 5,
                },
            },
            "output": "/private/log-path",
            "error": "private-raw-provider-error",
        }
        return {
            "run_id": _RUN,
            "revision": 9,
            "status": "active",
            "graph": {"nodes": [{"id": _NODE, "task": "fixture"}]},
            "nodes": {
                _NODE: {
                    "status": "running",
                    "attempt": 1,
                    "dispatch_id": _DISPATCH,
                    "role": "implementer",
                    "profile": "build-worker",
                    "handle": _HANDLE,
                }
            },
            "config": {
                "profiles": {
                    "build-worker": {
                        "model": "selected",
                        "harness": harness,
                        "runner": "acpx",
                        "connection": "connection-a",
                    }
                },
                "models": {"selected": {"id": requested_model}},
            },
            "executions": {
                _EXECUTION: {
                    **command,
                    "owner": {"execution_id": _EXECUTION, "process_group": 5, "platform": "posix"},
                },
                _INTENT_ONLY: command,
            },
            "events": [
                {
                    "event": "bound",
                    "node": _NODE,
                    "dispatch_id": _DISPATCH,
                    "handle": _HANDLE,
                    "model": confirmed_model,
                    "at": 11.0,
                },
                {"event": "packet_confirmed", "node": _NODE, "dispatch_id": _DISPATCH, "at": 12.0},
                {"event": "check_process", "node": _NODE, "execution_id": _EXECUTION, "at": 14.0},
                {"event": "poll", "at": 20.0},
                {"event": "session_replaced", "at": 30.0, "reason": "private-raw-provider-error"},
            ],
        }

    def test_cold_worktree_view_reads_questions_without_loading_writers(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=_RUN),
            resource_id=str(fixture.root),
            start_attempt_id="3" * 32,
        )
        binding = Binding(
            run_id=_RUN,
            workspace=str(fixture.root),
            config_path=fixture.config["_path"],
            mode="worktree",
            task="fixture",
            worker_scope=scope,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        with use_environment({CONTROL: str(self.directory)}):
            state = fixture.init()
            node = next(iter(state["nodes"]))
            state["nodes"][node]["status"] = "running"
            state["nodes"][node]["dispatch_id"] = _DISPATCH
            state["sessions"]["author"] = {"handle": _HANDLE, "model": "fixture"}
            state["pilot_questions"] = {}
            for key in ("accepted", "open", "stale"):
                state["pilot_questions"][key] = {
                    "id": key,
                    "text": "fixture",
                    "node_id": node,
                    "dispatch_id": _DISPATCH,
                    "agent_id": "author",
                    "epoch": 1 if key == "stale" else 0,
                    "handle": _HANDLE,
                    "final_failure": False,
                    "delivery": "accepted" if key == "accepted" else "open",
                }
            sqlite_run_repository.save_progress(fixture.root, state, ())
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from factory.isolated_runs import receiver, observation_reader, receiver_read
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.provider import current_database
directory = Path(sys.argv[2])
binding = receiver.read_binding(directory)
assert current_database().runs.observation_slice(Path.cwd(), binding.run_id, 0, 1)
view = receiver_read.observe_view(directory, bound_closed=True)
assert {q.id: q.delivery for q in view.questions} == {
    "accepted": "accepted", "open": "open", "stale": "closed"
}
loaded = {
    "factory.runtime.implement_runtime", "factory.runtime.workflow_graph",
    "factory.review.review_run", "factory.database.sqlite.review_db",
    "factory.runtime.workflow_config", "pydantic_graph",
} & sys.modules.keys()
assert not loaded, loaded
"""
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(TOOLING_ROOT), str(self.directory)],
            cwd=fixture.root,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_slow_cut_does_not_cost_the_next_idle_heartbeat(self) -> None:
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=_RUN), resource_id="sandbox-fixture"
        )
        request = ObservationRequest(source=source, next_fact=0, lease_ms=1750)
        clock = _ObservationClock()
        sent: list[float] = []
        delays = iter([0.05, 0.05, 0.6])

        class Output(io.BytesIO):
            def flush(self) -> None:
                sent.append(clock.monotonic())
                super().flush()

        def cut(*_args: object) -> None:
            clock.sleep(next(delays))

        output = Output()
        with (
            chdir(self.directory),
            patch.object(observation_reader, "time", clock),
            patch.object(observation_reader, "current_database") as database,
            patch.object(receiver_read, "process_status", return_value="alive"),
        ):
            database.return_value.runs.observation_slice.side_effect = cut
            observation_reader.serve_observation(self.directory, request, output, 2.5)
        decoder = ObservationDecoder(request)
        kinds = [frame.kind for frame in decoder.feed(output.getvalue())]
        decoder.finish(0)
        gaps = [end - start for start, end in pairwise(sent)]
        self.assertLess(max(gaps), observation_transport.IDLE_SECONDS)
        self.assertEqual(kinds, ["ready", "view", "pulse", "view", "end"])

    def test_follow_reads_private_managed_seal_before_control_acceptance(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        root = fixture.root
        binding = Binding(
            run_id=_RUN,
            workspace=str(root),
            config_path=fixture.config["_path"],
            mode="container",
            task="fixture",
            resource_id="sandbox-fixture",
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        with use_environment({CONTROL: str(self.directory)}):
            state = fixture.init()
            self.assertEqual((state["run_id"], state["origin"]), (_RUN, "managed"))
            name = f".factory/memory/history/{_RUN}/retained"
            fixture.ledger.runs.store_artifact(root, _RUN, Artifact(name, "attachment", b"body"))
            active = sqlite_run_repository.observation_slice(root, _RUN, len(state["events"]), 1)
            lifecycle_graph.archive(fixture.ledger, "cancelled", "fixture closed", None)
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=_RUN), resource_id="sandbox-fixture"
        )
        assert active is not None and active.artifact_head > 0
        request = ObservationRequest(
            source=source, next_fact=active.head, lease_ms=1000, page_limit=1
        )

        def follow() -> list[ObservationFrame]:
            output = io.BytesIO()
            with patch.object(observation_reader, "time", _ObservationClock()):
                observation_reader.serve_observation(self.directory, request, output, 2.0)
            decoder = ObservationDecoder(request)
            frames = list(decoder.feed(output.getvalue()))
            decoder.finish(0)
            return frames

        with use_environment({}), chdir(root):
            sealed = sqlite_run_repository.observation_slice(root, _RUN, active.head, 1)
            assert sealed is not None and sealed.seal is not None
            self.assertGreaterEqual(sealed.artifact_head, active.artifact_head)
            self.assertIsNone(receiver_read.journal(root, binding))
            with self.assertRaises(FileNotFoundError):
                sqlite_history_repository.archived_state(root, _RUN)
            frames = follow()
            view = next(frame.payload for frame in frames if isinstance(frame, ViewFrame))
            self.assertEqual(view.artifact_head, sealed.artifact_head)
            assert view.control.result is not None
            self.assertEqual(view.control.result.outcome, "cancelled")
            page = next(frame.payload for frame in frames if isinstance(frame, PageFrame))
            self.assertEqual((page.start, page.end), (active.head, sealed.head))
            self.assertEqual(page.facts[-1].kind, "archived")
            # Replay the last active cut as if sealing committed just before the View read.
            with patch.object(
                sqlite_run_repository, "observation_slice", side_effect=[active, sealed, sealed]
            ):
                raced = follow()
            self.assertEqual([f.payload for f in raced if isinstance(f, PageFrame)], [page])
            with self.assertRaises(FileNotFoundError):
                sqlite_history_repository.archived_state(root, _RUN)
            with (
                patch.object(
                    isolated_run_history,
                    "ClosedReadBudget",
                    return_value=ClosedReadBudget(bytes_left=1),
                ),
                self.assertRaisesRegex(ValueError, "metadata budget"),
            ):
                follow()
            with workflow_db.database(root) as db:
                db.execute("UPDATE runs SET sha256=? WHERE run_id=?", ("b" * 64, _RUN))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                follow()

    def test_start_receipt_published_after_pid_sample_waits_for_next_view(self) -> None:
        directory = self.directory
        binding = read_binding(directory).model_copy(update={"start_attempt_id": "a" * 32})
        atomic_json(directory / "start.json", binding.model_dump())
        assert binding.resource_id and binding.start_attempt_id
        receipt = StartReceipt(
            run_id=_RUN, resource_id=binding.resource_id, start_attempt_id=binding.start_attempt_id
        )
        started = receiver_read.process_started(os.getpid())
        assert started
        writer = Process(pid=os.getpid(), started=started)
        sample = receiver_read.process_status

        def publish_after_sample(path: Path, name: str) -> str:
            status = sample(path, name)
            if status == "unstarted":
                atomic_json(path / "receiver.pid", writer.model_dump())
                atomic_json(path / "start-receipt.json", receipt.model_dump())
            return status

        def follow() -> list[ObservationView]:
            source = FactSource(
                address=RunAddress(factory_id="fixture", run_id=_RUN),
                resource_id=receipt.resource_id,
                start_attempt_id=receipt.start_attempt_id,
            )
            request = ObservationRequest(source=source, next_fact=0, lease_ms=1000)
            output = io.BytesIO()
            with chdir(directory), patch.object(observation_reader, "time", _ObservationClock()):
                observation_reader.serve_observation(directory, request, output, 2.0)
            decoder = ObservationDecoder(request)
            views = [
                f.payload.control
                for f in decoder.feed(output.getvalue())
                if isinstance(f, ViewFrame)
            ]
            decoder.finish(0)
            return views

        for mode in ("observe", "bound", "follow"):
            with (
                self.subTest(mode=mode),
                patch.object(receiver_read, "process_status", side_effect=publish_after_sample),
            ):
                (directory / "receiver.pid").unlink(missing_ok=True)
                (directory / "start-receipt.json").unlink(missing_ok=True)
                if mode == "follow":
                    views = follow()
                elif mode == "bound":
                    views = [observe_view(directory, bound_closed=True) for _ in range(2)]
                else:
                    views = [observe(directory) for _ in range(2)]
                self.assertEqual(
                    [(v.process, v.start_receipt) for v in views],
                    [("unstarted", None), ("alive", receipt)],
                )
        with patch.object(receiver_read, "process_started", return_value=None):
            crashed = observe_view(directory, bound_closed=True)
        self.assertEqual(
            (crashed.process, crashed.abrupt_exit, crashed.start_receipt), ("exited", True, receipt)
        )
        atomic_json(directory / "receiver.exited", {"exit_code": 0})
        finished = observe_view(directory, bound_closed=True)
        self.assertEqual(
            (finished.process, finished.abrupt_exit, finished.start_receipt),
            ("exited", False, receipt),
        )

    def test_exit_during_journal_read_never_marks_active_view_as_exited(self) -> None:
        marker = self.directory / "receiver.exited"

        def closing_read(*_args: object) -> dict[str, object]:
            atomic_json(marker, {"exit_code": 0})
            return self._state()

        for read in (observe, observe_view):
            with (
                self.subTest(read=read.__name__),
                patch.object(receiver_read, "process_status", return_value="alive"),
                patch.object(receiver_read, "journal", side_effect=closing_read),
            ):
                marker.unlink(missing_ok=True)
                view = read(self.directory)
                self.assertEqual(view.process, "alive")
                self.assertIsNone(view.result)

    def test_review_request_after_state_sample_waits_for_a_fresh_parent_view(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=_RUN),
            resource_id="sandbox-fixture",
            start_attempt_id="3" * 32,
        )
        binding = Binding(
            run_id=_RUN,
            workspace=str(fixture.root),
            config_path=fixture.config["_path"],
            mode="container",
            task="fixture",
            opensandbox=True,
            worker_scope=scope,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        receipt = StartReceipt(
            run_id=_RUN, resource_id=scope.resource_id, start_attempt_id=scope.start_attempt_id
        )
        atomic_json(self.directory / "start-receipt.json", receipt.model_dump())
        self.enterContext(use_environment({CONTROL: str(self.directory)}))
        state = fixture.init()
        request = ObservationRequest(
            source=FactSource(**scope.model_dump()), next_fact=len(state["events"]), lease_ms=1000
        )
        review = "code-review-" + "a" * 28
        writer = copy_context()

        def publish() -> None:
            state["events"].append({"event": "review_linked", "handoff": review, "at": 1.25})
            sqlite_run_repository.save_progress(fixture.root, state, ())
            with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                request_worker(_RUN, _DISPATCH, "native", review_id=review)

        read = isolated_run_history.finite_observation_state

        def sample(root: Path, run_id: str, *, terminal: bool) -> State | None:
            parent = read(root, run_id, terminal=terminal)
            if parent is not None and len(parent["events"]) == request.next_fact:
                writer.run(publish)
            return parent

        output = io.BytesIO()
        bound = (
            SimpleNamespace(node="managed-review-decision", generation=1),
            SimpleNamespace(evidence=[], handle="fixture", status="running"),
        )
        with (
            chdir(fixture.root),
            patch.object(observation_reader, "time", _ObservationClock()),
            patch.object(receiver_read, "process_status", return_value="alive"),
            patch.object(isolated_run_history, "finite_observation_state", side_effect=sample),
            patch.object(review_run, "managed_review_worker", return_value=bound) as worker,
        ):
            observation_reader.serve_observation(self.directory, request, output, 2.0)
            decoder = ObservationDecoder(request)
            frames = list(decoder.feed(output.getvalue()))
            decoder.finish(0)
            first, second = [f.payload.control for f in frames if isinstance(f, ViewFrame)]
            self.assertEqual((first.worker_requests, first.worker_evidence), ([], []))
            self.assertEqual([row.review_id for row in second.worker_requests], [review])
            self.assertEqual([row.status for row in second.worker_evidence], ["active"])
            worker.assert_called_once_with(fixture.root, _RUN, review, _DISPATCH)
            self.assertEqual(
                [fact.kind for f in frames if isinstance(f, PageFrame) for fact in f.payload.facts],
                ["review_linked"],
            )
            worker.return_value = None
            with self.assertRaisesRegex(Invalid, "no protected process attempt"):
                observe_view(self.directory, bound_closed=True)
            with (
                patch.object(receiver_read, "journal", return_value=self._state()),
                self.assertRaisesRegex(Invalid, "another Implement graph"),
            ):
                observe_view(self.directory)

    def test_live_exit_between_cut_and_view_preserves_success_and_real_failure(self) -> None:
        marker = self.directory / "receiver.exited"
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=_RUN), resource_id="sandbox-fixture"
        )
        request = ObservationRequest(source=source, next_fact=0, lease_ms=1000)
        active = dict(self._state(), events=[], nodes={}, executions={})
        failed = dict(active, revision=10)
        closed = dict(active, status="completed", revision=10, isolated_accepted_sha="a" * 40)
        cut = ObservationSlice((1, 2), 0, 0, None, ())
        for success in (True, False):
            marker.unlink(missing_ok=True)
            output = io.BytesIO()
            with (
                self.subTest(success=success),
                chdir(self.directory),
                patch.object(observation_reader, "time", _ObservationClock()),
                patch.object(observation_reader, "current_database") as database,
                patch.object(receiver_read, "process_status", return_value="alive"),
                patch.object(isolated_run_history, "finite_observation_state") as journal,
            ):

                def read(
                    *_args: object, terminal: bool, completed: bool = success
                ) -> dict[str, object]:
                    self.assertEqual(terminal, completed and marker.exists())
                    if marker.exists():
                        return closed if completed else failed
                    atomic_json(marker, {"exit_code": 0} if completed else {"error": "fixture"})
                    return active

                journal.side_effect = read
                sealed = ObservationSlice((1, 2), 0, 0, "b" * 64, ())
                database.return_value.runs.observation_slice.side_effect = [
                    cut,
                    sealed if success else cut,
                ]
                observation_reader.serve_observation(self.directory, request, output, 2.0)
                decoder = ObservationDecoder(request)
                views = [
                    frame.payload.control
                    for frame in decoder.feed(output.getvalue())
                    if isinstance(frame, ViewFrame)
                ]
                decoder.finish(0)
                self.assertEqual([view.process for view in views], ["alive", "exited"])
                self.assertIsNone(views[0].result)
                self.assertEqual(journal.call_count, 2)
                self.assertEqual(
                    [v.journal_status.revision for v in views if v.journal_status], [9, 10]
                )
                self.assertFalse(views[1].abrupt_exit)
                if success:
                    assert views[1].result is not None
                    self.assertEqual(views[1].result.outcome, "completed")
                else:
                    self.assertIsNone(views[1].result)

    def test_fresh_progress_uses_confirmed_event_and_current_dispatch(self) -> None:
        with (
            patch("factory.isolated_runs.receiver_read.journal", return_value=self._state()),
            patch(
                "factory.runtime.command_worker.active_timing",
                return_value=None,
            ),
        ):
            first = observe(self.directory)
            self.assertEqual(observe(self.directory), first)
            with patch(
                "factory.isolated_runs.receiver_read.project_ledger_fact",
                side_effect=AssertionError("compact status projected public facts"),
            ):
                compact = observe_view(self.directory)
            self.assertEqual(compact.model_dump(), first.model_dump(exclude={"facts"}))
        self.assertEqual((first.last_event, first.last_progress_at), ("check_process", 14.0))
        self.assertEqual([command.execution_id for command in first.active_commands], [_EXECUTION])
        (command,) = first.active_commands
        self.assertEqual(command.stage, "static")
        self.assertIsNone(command.remaining_seconds)
        self.assertIsNone(command.overdue)
        (route,) = first.role_routes
        self.assertEqual((route.role, route.profile), ("implementer", "build-worker"))
        self.assertEqual(
            (route.requested_model, route.confirmed_model), ("gpt-requested", "gpt-confirmed")
        )
        self.assertEqual(
            (route.requested_runner, route.requested_connection), ("acpx", "connection-a")
        )
        self.assertIsNone(route.confirmed_runner)
        self.assertIsNone(route.confirmed_provider)
        output = first.model_dump_json()
        for secret in (_HANDLE, "/private/", "private-argv", "private-raw-provider-error"):
            self.assertNotIn(secret, output)

    def test_provider_qualified_model_keeps_the_requested_and_confirmed_ids(self) -> None:
        model = "openrouter/z-ai/glm-5.3"
        with (
            patch(
                "factory.isolated_runs.receiver_read.journal",
                return_value=self._state(requested_model=model, confirmed_model=model),
            ),
            patch(
                "factory.runtime.command_worker.active_timing",
                return_value=None,
            ),
        ):
            (route,) = observe(self.directory).role_routes
        self.assertEqual((route.requested_model, route.confirmed_model), (model, model))

    def test_model_ids_exclude_paths_urls_and_credential_markers(self) -> None:
        for model in (
            "https://private.example/model",
            "/private/model",
            r"C:\private\model",
            "provider/../private",
            "provider/./model",
            "provider//model",
            "openrouter/Sk-proj-fixture-marker",
            "openrouter/github_pat_fixture_marker",
        ):
            with (
                self.subTest(model=model),
                patch(
                    "factory.isolated_runs.receiver_read.journal",
                    return_value=self._state(requested_model=model, confirmed_model=model),
                ),
                patch(
                    "factory.runtime.command_worker.active_timing",
                    return_value=None,
                ),
            ):
                (route,) = observe(self.directory).role_routes
                self.assertIsNone(route.requested_model)
                self.assertIsNone(route.confirmed_model)

    def test_active_deadline_requires_comparable_physical_receipt(self) -> None:
        timings = iter((("lint-app", 2.5), ("lint-app", -1.25), ("/private/checks", -6.0)))
        previous = settings().get(CONTROL)

        def timing(root: Path, execution_id: str, receipt: object) -> tuple[str, float]:
            self.assertEqual(settings().get(CONTROL), str(self.directory))
            self.assertEqual((root, execution_id), (self.directory, _EXECUTION))
            return next(timings)

        with (
            patch(
                "factory.isolated_runs.receiver_read.journal",
                return_value=self._state(confirmed_model="sk-unexpected-model-credential"),
            ),
            patch(
                "factory.runtime.command_worker.active_timing",
                side_effect=timing,
            ),
        ):
            before, after, invalid = (observe(self.directory) for _ in range(3))
        self.assertEqual(settings().get(CONTROL), previous)
        (command,) = before.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("lint-app", 2.5, False)
        )
        (command,) = after.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("lint-app", -1.25, True)
        )
        (command,) = invalid.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("static", None, None)
        )
        self.assertIsNone(before.role_routes[0].confirmed_model)

    def test_observation_with_no_journal_leaves_checkout_untouched(self) -> None:
        before = sorted(self.directory.iterdir())
        status = observe(self.directory)
        self.assertEqual(sorted(self.directory.iterdir()), before)
        self.assertIsNone(status.journal)
        self.assertIsNone(status.last_event)
        self.assertIsNone(status.last_progress_at)
        self.assertEqual(status.active_commands, [])

    def test_provider_pause_is_projected_for_the_current_opencode_dispatch_only(self) -> None:
        active = self._state(harness="opencode")
        with (
            patch(
                "factory.isolated_runs.receiver_read.journal", side_effect=[active, self._state()]
            ),
            patch(
                "factory.runtime.command_worker.active_timing",
                return_value=None,
            ),
            patch(
                "factory.isolated_runs.receiver_read.current_provider_pause_observation",
                return_value=SimpleNamespace(
                    pause={
                        "kind": "rate_limit",
                        "resume_after": 60.0,
                        "raw": "private-provider-text",
                    },
                    ended=False,
                ),
            ) as read_pause,
        ):
            paused = observe(self.directory)
            ordinary = observe(self.directory)
        read_pause.assert_called_once_with(self.directory, active, _DISPATCH)
        (route,) = paused.role_routes
        self.assertEqual(route.provider_pause, {"kind": "rate_limit", "resume_after": 60.0})
        self.assertEqual(route.confirmed_runner, "acpx")
        self.assertIsNone(ordinary.role_routes[0].provider_pause)
        self.assertNotIn("private-provider-text", paused.model_dump_json())

    def _wire(self, stream: str, *frames: object, complete: bool = True) -> None:
        path = self.directory / stream
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(json.dumps(frame) for frame in frames)
        path.write_text(text + ("\n" if complete else ""), encoding="utf-8")

    def _route(
        self,
        stream: str,
        *events: dict[str, object],
        registered: bool = True,
        additional_streams: tuple[str, ...] = (),
    ) -> RoleRoute:
        state = self._state(harness="opencode")
        state["transport_artifacts"] = [stream, *additional_streams] if registered else []
        requested = {
            "event": "transport_requested",
            "at": 40.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": stream,
        }
        state["events"] = [requested, *events]
        with (
            patch("factory.isolated_runs.receiver_read.journal", return_value=state),
            patch(
                "factory.runtime.command_worker.active_timing",
                return_value=None,
            ),
        ):
            (route,) = observe(self.directory).role_routes
        return route

    def test_matching_explicit_clear_ends_only_the_same_prompt_pause(self) -> None:
        stream = ".factory/memory/state/first.stdout"
        self._wire(stream, _PROMPT, _PAUSE, _retry(None, session="other-session"))
        paused = self._route(stream)
        self.assertEqual(paused.provider_pause, {"kind": "rate_limit", "resume_after": None})
        self.assertFalse(paused.provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _CLEAR)
        ended = self._route(stream)
        self.assertTrue(ended.provider_pause_ended)
        self.assertIsNone(ended.provider_pause)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _PAUSE)
        self.assertFalse(self._route(stream).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _PROMPT)
        self.assertFalse(self._route(stream).provider_pause_ended)

    def test_old_end_evidence_does_not_follow_a_new_prompt_on_the_same_dispatch(self) -> None:
        stream = ".factory/memory/state/first.stdout"
        other = ".factory/memory/state/second.stdout"
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR)
        self.assertTrue(self._route(stream).provider_pause_ended)
        self._wire(other, {**_PROMPT, "id": 8}, _CLEAR)
        requested = {
            "event": "transport_requested",
            "at": 50.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": other,
        }
        self.assertFalse(
            self._route(stream, requested, additional_streams=(other,)).provider_pause_ended
        )

    def test_terminal_end_requires_matching_successful_transport_and_complete_file(self) -> None:
        stream = ".factory/memory/state/prompt.stdout"
        returned = {
            "event": "transport_returned",
            "at": 45.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": stream,
            "exit_code": 0,
        }
        self._wire(stream, _PROMPT, _PAUSE, _RESULT)
        self.assertTrue(self._route(stream, returned).provider_pause_ended)
        self.assertFalse(self._route(stream).provider_pause_ended)
        self.assertFalse(self._route(stream, returned, registered=False).provider_pause_ended)
        for wrong in (
            {"status": "stale"},
            {"event": "transport_interrupted"},
            {"exit_code": 1},
            {"dispatch_id": "a" * 32},
            {"session": "different-handle"},
            {"stdout": ".factory/memory/state/other.stdout"},
        ):
            with self.subTest(wrong=wrong):
                self.assertFalse(self._route(stream, {**returned, **wrong}).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, {**_RESULT, "id": 8})
        self.assertFalse(self._route(stream, returned).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR)
        interrupted = {**returned, "event": "transport_interrupted"}
        self.assertFalse(self._route(stream, interrupted).provider_pause_ended)
        self._wire(
            stream,
            _PROMPT,
            _PAUSE,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "error": {
                    "code": -32000,
                    "message": "private response",
                    "data": {"errorName": "provider.rate-limit", "retryAfterMs": 1000},
                },
            },
        )
        terminal_pause = self._route(stream, {**returned, "exit_code": 1})
        self.assertEqual(
            terminal_pause.provider_pause, {"kind": "rate_limit", "resume_after": 46.0}
        )
        self.assertFalse(terminal_pause.provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, complete=False)
        self.assertFalse(self._route(stream).provider_pause_ended)
        (self.directory / stream).unlink()
        self.assertFalse(self._route(stream, returned).provider_pause_ended)


@pytest.mark.level("integration")
def test_page_selects_range_before_projection_and_preserves_wire_budget(
    request: pytest.FixtureRequest,
) -> None:
    state = WorkflowFixture(request.addfinalizer).init()
    events: list[LedgerEvent] = [
        {
            "event": "pilot_question" if index % 2 else "task_checkout_reserved",
            "at": float(index),
            "node": "test-node",
            "task": "task",
            "reason": "public checkout reason" if index % 2 == 0 else "private reason",
            "request_id": "question",
            "stderr": "private stderr",
            "authorization": "private authorization",
        }
        for index in range(512)
    ]
    state["events"] = events
    for step in (1, 8, 64):
        with patch(
            "factory.isolated_runs.receiver_read.project_ledger_fact", wraps=project_ledger_fact
        ) as project:
            pages = [project_fact_page(state, start, limit=step) for start in range(0, 512, step)]
            assert project.call_count == 512
        payloads = [page.model_dump_json() for page in pages]
        assert all("private" not in payload for payload in payloads)
        assert all(len(payload.encode()) <= FACT_FRAME_BYTES for payload in payloads)
        assert all(
            FactPage.model_validate_json(payload) == page
            for payload, page in zip(payloads, pages, strict=True)
        )
        assert [page.end for page in pages] == list(range(step, 513, step))
    for head in (0, 1, 64, 65):
        state["events"] = events[:head]
        page = project_fact_page(state, 0)
        assert (page.start, page.head, page.end) == (0, head, min(head, 64))
        assert not project_fact_page(state, head).facts
    state["events"] = [{**event, "task": "Ю" * 4_000} for event in events[:64]]
    limited = project_fact_page(state, 0)
    wire = f'{{"seq":9223372036854775807,"kind":"page","payload":{limited.model_dump_json()}}}\n'
    assert 0 < limited.end < 64
    assert len(wire.encode()) <= FACT_FRAME_BYTES
    state["events"][limited.end]["task"] = "Ю" * FACT_FRAME_BYTES
    with pytest.raises(ValueError, match="fact exceeds its byte limit"):
        project_fact_page(state, limited.end)
    invalid_facts: tuple[tuple[str, dict[str, object]], ...] = (
        ("checkpoint", {"at": 1.0}),
        ("poll", {"at": float("inf")}),
        ("poll", {"at": float("nan")}),
        ("poll", {"at": 1.0, "reason": "private"}),
        ("poll", {"at": 1.0, "node": {"private": 1}}),
        ("poll", {"at": True}),
    )
    for kind, data in invalid_facts:
        with pytest.raises(ValueError, match="Ledger fact"):
            LedgerFact(source_id="ledger:synthetic:0", kind=kind, data=data)


def _observation_fixture() -> tuple[ObservationRequest, tuple[ObservationFrame, ...]]:
    source = FactSource(address=RunAddress(factory_id="fixture", run_id=_RUN), resource_id="/тест")
    request = ObservationRequest(source=source, next_fact=0, lease_ms=200)
    return request, (
        ReadyFrame(
            seq=0,
            kind="ready",
            payload=Ready(source=source, protocol="factory-observation/1", requested_start=0),
        ),
        ViewFrame(
            seq=1,
            kind="view",
            payload=View(
                control=ObservationView(run_id=_RUN, process="unstarted"), artifact_head=0
            ),
        ),
        EndFrame(seq=2, kind="end", payload=End(reason="lease", sent_until=0)),
    )


@pytest.mark.level("unit")
def test_observation_decoder_handles_split_utf8_combined_lines_and_partial_eof() -> None:
    request, frames = _observation_fixture()
    wire = b"".join(map(encode_observation_frame, frames))
    split = wire.index("т".encode()) + 1
    decoder = ObservationDecoder(request)
    assert list(decoder.feed(wire[:split])) == []
    assert list(decoder.feed(wire[split:])) == list(frames)
    decoder.finish(0)
    partial = ObservationDecoder(request)
    assert list(partial.feed(wire[:-2])) == list(frames[:2])
    with pytest.raises(ObservationError, match="interrupted"):
        partial.finish(0)
    with pytest.raises(ObservationError, match="invalid"):
        list(decoder.feed(b" "))
    assert parse_observation_request(request.arguments()[1]) == request


@pytest.mark.level("unit")
@pytest.mark.parametrize(("has_end", "status"), [(False, 0), (True, 1)])
def test_observation_eof_needs_both_sealed_end_and_success(has_end: bool, status: int) -> None:
    request, frames = _observation_fixture()
    transmitted = frames if has_end else frames[:-1]
    decoder = ObservationDecoder(request)
    assert list(decoder.feed(b"".join(map(encode_observation_frame, transmitted)))) == list(
        transmitted
    )
    with pytest.raises(ObservationError, match="^observation-interrupted$"):
        decoder.finish(status)
    with pytest.raises(ObservationError, match="^observation-interrupted$"):
        decoder.finish(0)


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        (b'"seq":0', b'"seq":0,"seq":0', "invalid"),
        (b'"seq":0', b'"seq":false', "invalid"),
        (b'"seq":0', b'"seq":1', "invalid"),
        (b'"seq":0', b'"seq":1e400', "invalid"),
        (b',"worker_evidence":[]', b"", "invalid"),
        (b'"artifact_head":0', b'"artifact_head":[]', "invalid"),
        (b'"artifact_head":0', b'"artifact_head":' + b"[" * 20 + b"0" + b"]" * 20, "limit"),
        (b',"protocol":"factory-observation/1"', b"", "invalid"),
        (b"factory-observation/1", b"factory-observation/2", "invalid"),
        (b'"factory_id":"fixture"', b'"factory_id":"different"', "binding"),
        (b'"requested_start":0', b'"requested_start":1', "binding"),
        (b'"sent_until":0', b'"sent_until":1', "invalid"),
    ],
)
def test_observation_decoder_rejects_malformed_or_unbound_frames(
    original: bytes, replacement: bytes, error: str
) -> None:
    request, frames = _observation_fixture()
    wire = b"".join(map(encode_observation_frame, frames))
    assert original in wire
    decoder = ObservationDecoder(request)
    with pytest.raises(ObservationError, match=error):
        list(decoder.feed(wire.replace(original, replacement, 1)))
    with pytest.raises(ObservationError, match=error):
        decoder.finish(0)


@pytest.mark.level("unit")
def test_observation_decoder_bounds_pending_bytes_and_keeps_cancelled_session_closed() -> None:
    request, frames = _observation_fixture()
    decoder = ObservationDecoder(request)
    for _ in range(FACT_FRAME_BYTES // OBSERVATION_CHUNK_BYTES - 1):
        assert list(decoder.feed(b" " * OBSERVATION_CHUNK_BYTES)) == []
    with pytest.raises(ObservationError, match="limit"):
        list(decoder.feed(b" " * OBSERVATION_CHUNK_BYTES))
    decoder = ObservationDecoder(request)
    assert list(decoder.feed(encode_observation_frame(frames[0]))) == [frames[0]]
    decoder.cancel()
    with pytest.raises(ObservationError, match="cancelled"):
        list(decoder.feed(encode_observation_frame(frames[1])))
    with pytest.raises(ObservationError, match="cancelled"):
        decoder.finish(0)


@pytest.mark.level("unit")
def test_observation_cancel_fences_remaining_frames_in_the_same_chunk() -> None:
    request, frames = _observation_fixture()
    decoder = ObservationDecoder(request)
    pending = decoder.feed(b"".join(map(encode_observation_frame, frames)))
    assert next(pending) == frames[0]
    decoder.cancel()
    with pytest.raises(ObservationError, match="cancelled"):
        next(pending)
    with pytest.raises(ObservationError, match="cancelled"):
        decoder.finish(0)


@pytest.mark.level("unit")
def test_observation_codec_refuses_oversized_views_and_wrong_page_provenance() -> None:
    request, frames = _observation_fixture()
    view = ObservationView(
        run_id=_RUN,
        process="alive",
        journal="workflow.sqlite3",
        journal_status=JournalStatus(revision=1, status="active", nodes={}, answers={}),
    )
    oversized = ViewFrame(
        seq=1,
        kind="view",
        payload=View(
            control=view.model_copy(update={"unresolved_nodes": ["Ю" * FACT_FRAME_BYTES]}),
            artifact_head=0,
        ),
    )
    with pytest.raises(ObservationError, match="limit"):
        encode_observation_frame(oversized)

    wire = b"".join(
        map(
            encode_observation_frame,
            (
                frames[0],
                ViewFrame(seq=1, kind="view", payload=View(control=view, artifact_head=0)),
                PageFrame(
                    seq=2,
                    kind="page",
                    payload=FactPage(
                        start=0,
                        head=1,
                        facts=(
                            LedgerFact(
                                source_id="ledger:run-000000000000:0",
                                kind="poll",
                                data={"at": 1.0},
                            ),
                        ),
                    ),
                ),
            ),
        )
    )
    decoder = ObservationDecoder(request)
    stream = decoder.feed(wire)
    assert isinstance(next(stream), ReadyFrame)
    assert isinstance(next(stream), ViewFrame)
    with pytest.raises(ObservationError, match="binding"):
        next(stream)


@pytest.mark.level("integration")
def test_live_observation_slice_uses_constant_range_work_on_the_real_journal(
    request: pytest.FixtureRequest, record_property: Callable[[str, object], None]
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    state = fixture.init()
    run = state["run_id"]
    steps = 0
    statements: list[str] = []

    def progress() -> int:
        nonlocal steps
        steps += 1
        return 0

    @contextmanager
    def measured(
        path: Path, schema: str, name: str, timeout: float, *, initial: bool
    ) -> Iterator[sqlite3.Connection]:
        with observation_snapshot(path, schema, name, timeout, initial=initial) as db:
            assert db is not None
            db.set_progress_handler(progress, 1)
            db.set_trace_callback(statements.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)

    metrics = {}
    for head in (256, 4_096):
        state["events"].extend(
            {
                "at": float(index),
                "event": "poll",
                "node": "fixture",
                "reason": "private reason",
                "authorization": "synthetic private marker",
            }
            for index in range(len(state["events"]), head)
        )
        fixture.ledger.runs.save_progress(fixture.root, state, ())
        steps = 0
        statements.clear()
        with patch.object(sqlite_run_repository, "observation_snapshot", measured):
            start = head - 64
            before = time.process_time()
            cut = fixture.ledger.runs.observation_slice(fixture.root, run, start, 64)
            page_cpu_ms = (time.process_time() - before) * 1_000
        assert cut is not None and cut.head == head and len(cut.events) == 64
        assert all("reason" not in event and "authorization" not in event for event in cut.events)
        selected = project_fact_slice(run, start, cut.head, cut.events)
        assert selected == project_fact_page(state, start)
        with closing(sqlite3.connect(workflow_db.database_path(fixture.root))) as db:
            access = [
                sql
                for sql in statements
                if sql.lstrip().startswith(
                    ("SELECT MAX(ordinal)", "SELECT name,ordinal", "SELECT id,name,ordinal")
                )
            ]
            assert len(access) == 3
            for sql in access:
                plan = db.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
                assert any("graph_ledger_ordinals" in row[-1] for row in plan), plan
        before = time.process_time()
        fixture.ledger.read()
        view_state_cpu_ms = (time.process_time() - before) * 1_000
        metrics[head] = (steps, page_cpu_ms, view_state_cpu_ms)
    assert metrics[4_096][0] <= metrics[256][0] * 1.2
    record_property("observation_range_work", json.dumps(metrics, sort_keys=True))
    with closing(sqlite3.connect(workflow_db.database_path(fixture.root))) as db, db:
        db.execute(
            """DELETE FROM graph_records WHERE run_id=? AND domain='run'
               AND collection='events' AND ordinal=4060""",
            (run,),
        )
    with pytest.raises(ValueError, match="Invalid Ledger event order"):
        fixture.ledger.runs.observation_slice(fixture.root, run, 4_032, 64)
