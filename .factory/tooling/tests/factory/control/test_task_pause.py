"""Task question holds keep dependencies and active occupations intact."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import pytest

from factory.database.sqlite.workflow_db import database, request_worker_slot
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.receiver_driver import _local_question_driver
from factory.runtime.implement_runtime import (
    acknowledge_pilot_answer,
    drive_managed_worktree_graph,
    issue_pilot_answer,
    open_pilot_question,
    record_pilot_answer,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import pool
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class TaskPauseTests(TestCase):
    def setUp(self) -> None:
        fixture = self.fixture = WorkflowFixture(self.addCleanup)
        fixture.batch()
        fixture.g["tasks"]["second"].update(depends_on=[], scope=["lib/second.dart"])
        fixture.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
        (fixture.root / "lib/second.dart").write_text("before")
        fixture.config["_limits"][pool(fixture.config, "code-explorer")] = 4
        second = next(node for node in fixture.g["nodes"] if node["id"] == "write-second")
        second.update(depends_on=[], owns=["lib/second.dart"])
        for reader, task in (
            ("ask-label", "label"),
            ("peer-label", "label"),
            ("read-second", "second"),
            ("check-second", "second"),
        ):
            fixture.g["agents"][reader] = {"role": "code-explorer", "profile": "code-explorer"}
            fixture.g["nodes"].append(
                {
                    "id": reader,
                    "task": task,
                    "stage": "explore",
                    "agent": reader,
                    "depends_on": [],
                    "owns": [],
                    "resources": [],
                }
            )
            writer = next(node for node in fixture.g["nodes"] if node["id"] == f"write-{task}")
            writer["depends_on"].append(reader)
        fixture.init()

    def finish_read(self, node: str) -> None:
        self.fixture.ledger.finish(
            node, self.fixture.report(node, stage_result="EXPLORED", evidence="Inspected scope")
        )

    def test_two_questions_hold_only_their_tasks_and_never_satisfy_acceptance(self) -> None:
        fixture = self.fixture
        fixture.start("ask-label")
        ledger = fixture.ledger
        dispatch = ledger.read()["nodes"]["ask-label"]["dispatch_id"]
        tickets = ledger.next_actions()["assignment_tickets"]
        worker_pool = pool(fixture.config, "code-explorer")
        run_id = ledger.read()["run_id"]
        with database(fixture.root) as db:
            for reader in ("peer-label", "read-second"):
                self.assertFalse(
                    request_worker_slot(db, run_id, tickets[reader], worker_pool, "shared", 0)
                )
        question = open_pilot_question(ledger, "ask-label", dispatch, "Confirm scope?")
        self.assertEqual(question["task_id"], "label")
        with database(fixture.root) as db:
            rows = db.execute(
                "SELECT dispatch_id,ready,status FROM worker_requests WHERE run_id=?", (run_id,)
            )
            requests = {ticket: (ready, status) for ticket, ready, status in rows}
        self.assertEqual(requests[tickets["peer-label"]], (0, "waiting"))
        self.assertEqual(requests[tickets["read-second"]], (1, "granted"))
        actions = ledger.next_actions()
        self.assertEqual(
            actions["blockers"].get("peer-label"), "Task is waiting for its owner answer"
        )
        self.assertIn("read-second", actions["assignment_tickets"])
        self.assertIn("check-second", actions["assignment_tickets"])
        self.assertNotIn("verify-all", actions["verification_tickets"])

        def drive(node: str) -> bool:
            if node == "ask-label":
                return True
            fixture.start(node)
            if node == "check-second":
                attempt = ledger.read()["nodes"][node]
                open_pilot_question(ledger, node, attempt["dispatch_id"], "Second scope?")
                return True
            self.finish_read(node)
            return False

        drive_managed_worktree_graph(
            ledger,
            drive,
            stopped=lambda: False,
            finalize=lambda: self.fail("Questions must not finish the graph"),
        )
        other_dispatch = ledger.read()["nodes"]["check-second"]["dispatch_id"]
        other = next(
            item
            for item in ledger.read()["pilot_questions"].values()
            if item["dispatch_id"] == other_dispatch
        )
        self.assertEqual(ledger.read()["nodes"]["read-second"]["status"], "done")
        self.assertNotEqual(other["id"], question["id"])
        self.assertEqual(ledger.read()["nodes"]["ask-label"]["status"], "running")
        self.assertEqual(ledger.read()["nodes"]["check-second"]["status"], "running")

        fixture.ledger = ledger = Ledger(fixture.root)
        with self.assertRaisesRegex(Invalid, "another attempt or generation"):
            record_pilot_answer(ledger, question["id"], "reply", "Yes", False, dispatch, 1)
        record_pilot_answer(
            ledger, question["id"], "reply", "Yes", False, dispatch, question["epoch"]
        )
        delivery = issue_pilot_answer(ledger, question["id"])
        assert delivery is not None
        _, proof = delivery
        self.addCleanup(lambda: Path(proof).unlink(missing_ok=True))
        self.assertEqual(
            ledger.next_actions()["blockers"]["peer-label"], "Task is waiting for its owner answer"
        )
        self.assertEqual(ledger.read()["pilot_questions"][other["id"]]["delivery"], "open")
        acknowledge_pilot_answer(ledger, "ask-label", question["id"], "reply", dispatch, proof)
        self.assertNotIn("verify-all", ledger.next_actions()["verification_tickets"])
        fixture.start("peer-label")
        self.finish_read("peer-label")
        self.finish_read("ask-label")

        record_pilot_answer(
            ledger, other["id"], "other-reply", "No", False, other_dispatch, other["epoch"]
        )
        second_delivery = issue_pilot_answer(ledger, other["id"])
        assert second_delivery is not None
        _, second_proof = second_delivery
        self.addCleanup(lambda: Path(second_proof).unlink(missing_ok=True))
        acknowledge_pilot_answer(
            ledger, "check-second", other["id"], "other-reply", other_dispatch, second_proof
        )
        self.finish_read("check-second")
        for task in ("second", "label"):
            fixture.start(f"write-{task}")
            ledger.finish(f"write-{task}", fixture.report(f"write-{task}"))
            self.assertEqual(fixture.verify(f"verify-{task}")["outcome"], "PASS")
            self.assertNotIn("verify-all", ledger.next_actions()["verification_tickets"])
            ledger.accept(f"accept-{task}")
        self.assertIn("verify-all", ledger.next_actions()["verification_tickets"])
        events = ledger.read()["events"]
        issued = [event["dispatch_id"] for event in events if event["event"] == "reserved"]
        self.assertEqual(len(set(issued)), len(issued))
        self.assertEqual(sum(event["event"] == "pilot_question" for event in events), 2)

    def test_local_receiver_does_not_relaunch_a_parked_transport(self) -> None:
        fixture = self.fixture
        ledger = fixture.ledger
        proceed = Event()
        calls: list[str] = []
        binding = Binding(
            run_id=ledger.read()["run_id"],
            mode="worktree",
            task="Fixture questions",
            workspace=str(fixture.root),
            config_path=".factory/factory.yaml",
        )

        def attempt(_ledger: Ledger, _directory: Path, _binding: Binding, node: str) -> None:
            calls.append(node)
            fixture.start(node)
            if node == "ask-label":
                dispatch = ledger.read()["nodes"][node]["dispatch_id"]
                open_pilot_question(ledger, node, dispatch, "Pause the first reader")
                if not proceed.wait(timeout=5):
                    raise AssertionError("Fixture could not release original invocation")
            self.finish_read(node)

        with (
            patch("factory.isolated_runs.macos_worker.drive_attempt", attempt),
            ThreadPoolExecutor() as workers,
        ):
            drive = _local_question_driver(ledger, fixture.root, binding, workers)
            try:
                self.assertTrue(drive("ask-label"))
                self.assertFalse(drive("read-second"))
                self.assertTrue(drive("ask-label"))
                self.assertEqual(calls, ["ask-label", "read-second"])
                [question] = ledger.read()["pilot_questions"].values()
                record_pilot_answer(
                    ledger,
                    question["id"],
                    "reply",
                    "Yes",
                    False,
                    question["dispatch_id"],
                    question["epoch"],
                )
                issued = issue_pilot_answer(ledger, question["id"])
                assert issued is not None
                _, proof = issued
                self.addCleanup(lambda: Path(proof).unlink(missing_ok=True))
                acknowledge_pilot_answer(
                    ledger, "ask-label", question["id"], "reply", question["dispatch_id"], proof
                )
            finally:
                proceed.set()
            self.assertFalse(drive("ask-label"))
        self.assertEqual(calls, ["ask-label", "read-second"])

    def test_question_does_not_release_an_unknown_writer(self) -> None:
        fixture = self.fixture
        for name in ("ask-label", "peer-label"):
            fixture.start(name)
            self.finish_read(name)
        fixture.start("write-label")
        ledger = fixture.ledger
        dispatch = ledger.read()["nodes"]["write-label"]["dispatch_id"]
        question = open_pilot_question(ledger, "write-label", dispatch, "Clarify write scope?")
        ledger.unknown("write-label", "Provider outcome unknown", expected_dispatch=dispatch)

        reopened = Ledger(fixture.root)
        with self.assertRaisesRegex(Invalid, "QUEUED_SNAPSHOT"):
            fixture.claim("read-second")
        state = reopened.read()
        self.assertEqual(state["nodes"]["write-label"]["dispatch_id"], dispatch)
        self.assertEqual(state["nodes"]["write-label"]["status"], "unknown")
        self.assertEqual(state["pilot_questions"][question["id"]]["delivery"], "open")
        self.assertNotIn("pause_reason", state)
