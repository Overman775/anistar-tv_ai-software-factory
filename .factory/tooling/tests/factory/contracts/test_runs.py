"""Contract scenarios for durable run observation."""

import tempfile
import unittest
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import pytest

from factory.contracts.runs import (
    CallContext,
    PublicRunEvent,
    RunAddress,
    RunControl,
    RunUpdate,
)
from factory.control.observations import Observations
from factory.control.service import Control
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import Answer, Base, Request, Run
from factory.isolated_runs.host import answer, owner_answer
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import Invalid, digest


@pytest.mark.level("integration")
class ObservationContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = Registry(self.root)
        definition = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text()
        request = Request(key="one", task="task")
        run = Run(
            id="run-000000000001",
            request=request,
            definition=definition,
            definition_sha256=digest(definition.encode()),
            config_path=".factory/factory.yaml",
            mode="worktree",
            stage="queued",
            created_at=1.0,
            base=Base(commit="a" * 40, branch="main"),
        )
        self.registry.submit(request, run.config_path, lambda: run)
        factory_id = self.registry.project_id(create=True)
        assert factory_id is not None
        self.address = RunAddress(factory_id=factory_id, run_id=run.id)
        self.reader = CallContext(factory_id=factory_id, actions=frozenset({"read"}))
        self.writer = CallContext(factory_id=factory_id, actions=frozenset({"publish"}))
        self.store = Observations(self.registry)
        self.initial_cursor = self.store.events(self.reader, self.address)[-1].cursor

        def submit(config: str, request: Request) -> Run:
            return self.registry.submit(request, config, lambda: run)

        def answer_owner(run_id: str, reply: Answer) -> Run:
            return answer(self.registry, run_id, reply)

        self.wake = self.enterContext(patch("factory.isolated_runs.host.wake"))
        self.service = Control(
            self.registry,
            submit_request=submit,
            answer_owner=answer_owner,
            find_owner_answer=owner_answer,
            wake=self.wake,
        )
        self.control: RunControl = self.service

    def test_replay_survives_reopen_and_conflict_preserves_projection(self) -> None:
        update = RunUpdate(source_id="source-1", kind="question", data={"text": "Choose"})
        first = self.store.publish(self.writer, self.address, update)
        reopened = Observations(Registry(self.root))
        self.assertEqual(first, reopened.publish(self.writer, self.address, update))
        with self.assertRaises(Invalid):
            reopened.publish(
                self.writer,
                self.address,
                RunUpdate(source_id="source-1", kind="question", data={"text": "Changed"}),
            )
        self.assertEqual([first], reopened.events(self.reader, self.address, self.initial_cursor))

    def test_conflicting_source_rolls_back_checkpoint_and_projection(self) -> None:
        update = RunUpdate(source_id="same", kind="stage", data={"stage": "one"})
        self.store.publish(self.writer, self.address, update)
        before = self.registry.get(self.address.run_id)
        conflict = RunUpdate(source_id="same", kind="stage", data={"stage": "two"})
        with self.assertRaises(Invalid):
            self.registry.apply(
                before,
                lambda run: run.model_copy(update={"reason": "must roll back"}),
                facts=(conflict,),
            )
        self.assertEqual(self.registry.get(self.address.run_id), before)
        self.assertEqual(
            self.store.events(self.reader, self.address, self.initial_cursor),
            [self.store.publish(self.writer, self.address, update)],
        )

    def test_cursor_is_run_bound_and_access_precedes_read(self) -> None:
        event = self.store.publish(
            self.writer,
            self.address,
            RunUpdate(source_id="source-1", kind="stage", data={"stage": "running"}),
        )
        self.assertEqual([], self.store.events(self.reader, self.address, event.cursor))
        with self.assertRaises(Invalid):
            self.store.events(self.reader, self.address, "foreign-cursor")
        with self.assertRaises(Invalid):
            self.store.events(self.writer, self.address)
        with self.assertRaises(Invalid):
            self.store.events(
                self.reader, RunAddress(factory_id="foreign", run_id=self.address.run_id)
            )

    def test_owner_operations_check_right_and_address_before_touching_data(self) -> None:
        factory_id = self.address.factory_id
        foreign = RunAddress(factory_id="foreign", run_id=self.address.run_id)
        wrong_context = CallContext(factory_id=foreign.factory_id, actions=frozenset({"read"}))
        with (
            patch.object(self.registry, "control_run") as get,
            patch("factory.database.sqlite.isolated_run_registry._read_run") as read_run,
            patch.object(self.registry, "stop") as stop,
            patch.object(self.registry, "record_answer") as record_answer,
        ):
            with self.assertRaisesRegex(Invalid, "Access denied"):
                self.control.answer(self.reader, self.address, "q", "answer")
            with self.assertRaisesRegex(Invalid, "Access denied"):
                self.control.stop(self.reader, self.address, "reason")
            with self.assertRaisesRegex(Invalid, "Access denied"):
                next(self.control.watch(self.writer, self.address))
            with self.assertRaisesRegex(Invalid, "Access denied"):
                self.control.get(self.reader, foreign)
            with self.assertRaisesRegex(Invalid, "Access denied"):
                self.control.list(wrong_context, foreign.factory_id)
            with self.assertRaisesRegex(Invalid, "Access denied"):
                self.control.submit(self.reader, factory_id, "config", Request(key="k", task="t"))
            get.assert_not_called()
            read_run.assert_not_called()
            stop.assert_not_called()
            record_answer.assert_not_called()
        self.wake.assert_not_called()

    def test_two_readers_resume_without_gaps_or_duplicate_ids(self) -> None:
        first = self.store.publish(
            self.writer,
            self.address,
            RunUpdate(source_id="one", kind="stage", data={"stage": "running"}),
        )
        second = self.store.publish(
            self.writer,
            self.address,
            RunUpdate(source_id="two", kind="question", data={"text": "Choose"}),
        )
        third = self.store.publish(
            self.writer,
            self.address,
            RunUpdate(source_id="three", kind="stage", data={"stage": "waiting"}),
        )
        self.assertEqual(
            [second, third], self.store.events(self.reader, self.address, first.cursor)
        )
        self.assertEqual([third], self.store.events(self.reader, self.address, second.cursor))
        self.assertEqual(second, self.store.events(self.reader, self.address, first.cursor)[0])

    def test_event_between_history_and_wait_reaches_connected_reader(self) -> None:
        history_read = Event()
        release_reader = Event()
        real_events = self.registry.read_facts

        def at_boundary(
            address: RunAddress, after: str | None, limit: int | None
        ) -> tuple[bool, list[tuple[str, RunUpdate]]]:
            rows = real_events(address, after, limit)
            if not history_read.is_set():
                history_read.set()
                self.assertTrue(release_reader.wait(5))
            return rows

        received: list[PublicRunEvent] = []
        with patch.object(self.registry, "read_facts", side_effect=at_boundary):
            watcher = self.control.watch(self.reader, self.address, self.initial_cursor)
            thread = Thread(target=lambda: received.append(next(watcher)))
            thread.start()
            self.assertTrue(history_read.wait(5))
            expected = self.store.publish(
                self.writer,
                self.address,
                RunUpdate(source_id="boundary-question", kind="question", data={"text": "Choose"}),
            )
            release_reader.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(
            [expected.model_dump(mode="json")],
            [event.model_dump(mode="json", exclude_unset=True) for event in received],
        )
        watcher.close()
        self.assertIsNone(self.registry.get(self.address.run_id).finished_at)
