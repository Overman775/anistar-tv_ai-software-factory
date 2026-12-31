"""Exercise the local owner contract across saved replies and service reopening."""

import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from factory.contracts.runs import (
    CallContext,
    OwnerAnswerResult,
    RunAddress,
    RunControl,
    RunUpdate,
    WorkerAnswerResult,
)
from factory.control.service import Control
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import (
    Answer,
    CollectionGrant,
    PilotQuestionView,
    Question,
    Request,
    Run,
)
from factory.isolated_runs.host import answer, owner_answer
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import Invalid, digest

CONFIG = ".factory/factory.yaml"


@pytest.mark.level("integration")
class ControlServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = Registry(self.root)
        factory_id = self.registry.project_id(create=True)
        assert factory_id is not None
        self.context = CallContext(factory_id, frozenset({"submit", "read", "answer", "stop"}))
        self.wake = Mock()
        self.control = self.reopen()

    def reopen(self) -> RunControl:
        registry = Registry(self.root)

        def register(config: str, request: Request) -> Run:
            def new() -> Run:
                definition = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text()
                return Run(
                    id="run-" + uuid.uuid4().hex[:12],
                    request=request,
                    definition=definition,
                    definition_sha256=digest(definition.encode()),
                    config_path=config,
                    profile_id=self.context.factory_id,
                    collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
                    mode="worktree",
                    stage="queued",
                    created_at=1.0,
                )

            return registry.submit(request, config, new)

        def answer_owner(run_id: str, reply: Answer) -> Run:
            return answer(registry, run_id, reply)

        return Control(
            registry,
            submit_request=register,
            answer_owner=answer_owner,
            find_owner_answer=owner_answer,
            wake=self.wake,
        )

    def submit(self, key: str) -> RunAddress:
        return self.control.submit(
            self.context, self.context.factory_id, CONFIG, Request(key=key, task="request")
        ).address

    def test_submit_replays_one_saved_address_after_losing_the_reply(self) -> None:
        self.wake.side_effect = OSError("wake interrupted")
        with self.assertRaisesRegex(OSError, "wake interrupted"):
            self.submit("key")
        [original] = self.registry.list()
        self.control = self.reopen()
        self.wake.reset_mock(side_effect=True)
        self.assertEqual(self.submit("key").run_id, original.id)
        self.assertEqual(self.registry.list(), [original])
        self.wake.assert_called_once_with()
        self.wake.reset_mock()
        with self.assertRaisesRegex(Invalid, "different inputs"):
            self.control.submit(
                self.context, self.context.factory_id, CONFIG, Request(key="key", task="changed")
            )
        self.wake.assert_not_called()
        self.assertEqual(self.registry.list(), [original])

    def test_worker_answer_is_run_bound_and_replays_live_delivery_outcome(self) -> None:
        first = self.submit("one")
        second = self.submit("two")
        question = PilotQuestionView(
            id="question-one",
            text="Continue?",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=2,
            delivery="open",
        )
        self.registry.change(
            first.run_id,
            lambda run: run.model_copy(
                update={"pilot_bundle_sha256": "b" * 64, "questions": (question,)}
            ),
        )
        self.registry.change(
            second.run_id,
            lambda run: run.model_copy(update={"pilot_bundle_sha256": "b" * 64}),
        )
        self.wake.reset_mock()
        read_only = CallContext(self.context.factory_id, frozenset({"read"}))
        with self.assertRaisesRegex(Invalid, "Access denied"):
            self.control.answer(read_only, first, question.id, "Yes")
        with self.assertRaisesRegex(Invalid, "Question is not open for this run"):
            self.control.answer(self.context, second, question.id, "Yes")
        self.wake.assert_not_called()
        self.assertEqual(self.registry.pending_answers(second.run_id), [])
        with self.assertRaisesRegex(Invalid, "Final failure was not requested"):
            self.control.answer(self.context, first, question.id, "Yes", authorize_failure=True)
        recorded = self.control.answer(self.context, first, question.id, "Yes")
        assert isinstance(recorded, WorkerAnswerResult)
        self.assertEqual((recorded.kind, recorded.state), ("worker", "recorded"))
        self.assertNotIn("answer", recorded.model_dump())
        [command] = self.registry.pending_answers(first.run_id)
        self.assertEqual(
            (command.dispatch_id, command.epoch), (question.dispatch_id, question.epoch)
        )
        self.registry.answer_outcome(first.run_id, command, "unknown")
        self.control = self.reopen()
        uncertain = self.control.answer(self.context, first, question.id, "Yes")
        assert isinstance(uncertain, WorkerAnswerResult)
        self.assertEqual(uncertain.state, "unknown")
        self.assertEqual(uncertain.command_id, recorded.command_id)
        self.registry.answer_outcome(first.run_id, command, "accepted")
        self.wake.reset_mock()
        accepted = self.control.answer(self.context, first, question.id, "Yes")
        assert isinstance(accepted, WorkerAnswerResult)
        self.assertEqual(accepted.state, "accepted")
        self.assertEqual(accepted.command_id, recorded.command_id)
        with self.assertRaisesRegex(Invalid, "different answer"):
            self.control.answer(self.context, first, question.id, "No")
        self.wake.assert_not_called()

    def test_stop_retry_uses_saved_outcome_and_leaves_neighbor_untouched(self) -> None:
        first = self.submit("stop-this")
        second = self.submit("keep-this")
        neighbor = self.registry.get(second.run_id)
        self.wake.side_effect = OSError("wake interrupted")
        with self.assertRaisesRegex(OSError, "wake interrupted"):
            self.control.stop(self.context, first, "Cancel request")
        self.wake.reset_mock(side_effect=True)
        self.control = self.reopen()
        summary = self.control.stop(self.context, first, "Cancel request")
        self.assertEqual(summary.stop_reason, "Cancel request")
        self.assertEqual(summary.result, self.control.get(self.context, first).result)
        self.assertEqual(self.registry.get(second.run_id), neighbor)
        events = list(self.control.watch(self.context, first))
        self.assertEqual([event.kind for event in events].count("stop_requested"), 1)

    def test_summary_and_event_replay_hide_internal_resource_fields(self) -> None:
        address = self.submit("private-run")
        self.registry.change(
            address.run_id,
            lambda run: run.model_copy(
                update={
                    "resource_id": "private-resource",
                    "credential_names": ("PRIVATE_KEY",),
                    "metrics": {"checkout_seconds": 1.5, "private_metric": "hidden"},
                }
            ),
        )
        self.control.stop(self.context, address, "Stop reading fixture")
        public = self.control.get(self.context, address).model_dump(mode="json", exclude_unset=True)
        self.assertNotIn("resource_id", public)
        self.assertNotIn("credential_names", public)
        self.assertEqual(public["metrics"], {"checkout_seconds": 1.5})
        for event in self.control.watch(self.context, address):
            self.assertNotIn("resource_id", event.data.model_dump())
            self.assertNotIn("credential_names", event.data.model_dump())

    def test_task_hold_leaves_another_waiting_worker_eligible(self) -> None:
        address = self.submit("worker-queue")
        self.registry.change(address.run_id, lambda run: run.model_copy(update={"reserved": True}))
        held = Lease(run_id=address.run_id, dispatch="a" * 32, pool="fixture")
        free = Lease(run_id=address.run_id, dispatch="b" * 32, pool="fixture")
        self.assertFalse(self.registry.worker_lease(held, 0))
        self.assertFalse(self.registry.worker_lease(free, 0))

        self.registry.pause_worker_requests(address.run_id, [held.dispatch])

        self.assertTrue(self.registry.worker_lease(free, 1))
        self.assertFalse(self.registry.worker_lease(held, 1))

    def test_watch_reads_committed_terminal_event_after_an_empty_read(self) -> None:
        address = self.submit("watch-race")
        neighbor = self.submit("watch-neighbor")
        preceding = self.registry.read_facts(address, None)[1][-1][0]
        for index in range(9):
            self.registry.publish_fact(
                address.run_id,
                RunUpdate(source_id=f"fixture:{index}", kind="poll", data={"at": index + 1}),
            )
        ninth = self.registry.read_facts(address, preceding)[1][-1][0]
        barrier = Barrier(2)
        original = Registry.read_facts
        intercepted = False

        def read_facts(
            registry: Registry, selected: RunAddress, after: str | None, limit: int | None
        ) -> tuple[bool, list[tuple[str, RunUpdate]]]:
            nonlocal intercepted
            finished, rows = original(registry, selected, after, limit)
            self.assertLessEqual(len(rows), 2)
            if selected == address and after == ninth and not rows and not intercepted:
                self.assertFalse(finished)
                intercepted = True
                barrier.wait(timeout=5)
                barrier.wait(timeout=5)
            return finished, rows

        with (
            patch("factory.control.observations.WATCH_PAGE_SIZE", 2),
            patch.object(Registry, "read_facts", read_facts),
            ThreadPoolExecutor() as executor,
        ):
            watched = executor.submit(
                lambda: list(self.control.watch(self.context, address, preceding))
            )
            barrier.wait(timeout=5)
            Registry(self.root).stop(address.run_id, "Finish race fixture")
            barrier.wait(timeout=5)
            events = watched.result(timeout=5)
        self.assertTrue(intercepted)
        self.assertEqual(len(events), 11)
        self.assertEqual([event.kind for event in events].count("stop_requested"), 1)
        self.assertEqual(events[-1].kind, "stop_requested")
        self.assertEqual(len({event.cursor for event in events}), len(events))

        self.control = self.reopen()
        replay = list(self.control.watch(self.context, address, preceding))
        self.assertEqual(events, replay)
        self.assertEqual(
            events[4:], list(self.control.watch(self.context, address, events[3].cursor))
        )
        self.assertEqual([], list(self.control.watch(self.context, address, events[-1].cursor)))
        with self.assertRaisesRegex(Invalid, "Invalid run cursor"):
            list(self.control.watch(self.context, neighbor, events[-1].cursor))

    def test_slow_reader_drains_facts_until_terminal_snapshot_is_empty(self) -> None:
        address = self.submit("slow-reader")
        self.registry.stop(address.run_id, "Finish before subscribing")
        watched = self.control.watch(self.context, address)
        self.assertTrue(any(row.kind == "stop_requested" for row in watched))
        for tick in range(1, 4):
            cursor = self.registry.publish_fact(
                address.run_id,
                RunUpdate(source_id=f"late-{tick}", kind="poll", data={"at": tick}),
            )
            row = next(watched)
            self.assertEqual((cursor, f"late-{tick}"), (row.cursor, row.source_id))
        self.assertEqual([], list(watched))

    def test_owner_answer_is_tagged_and_preserves_safe_summary(self) -> None:
        address = self.submit("owner-answer")
        self.registry.change(
            address.run_id,
            lambda run: run.model_copy(
                update={
                    "stage": "waiting",
                    "pilot_bundle_sha256": "b" * 64,
                    "question": Question(id="owner-question", text="Continue?"),
                }
            ),
        )
        result = self.control.answer(self.context, address, "owner-question", "Yes")
        assert isinstance(result, OwnerAnswerResult)
        self.assertEqual(result.kind, "owner")
        self.assertEqual(result.summary.address, address)
        assert result.receipt is not None
        self.assertEqual(result.receipt.state, "recorded")
        self.assertNotIn("answer", result.summary.model_dump())
