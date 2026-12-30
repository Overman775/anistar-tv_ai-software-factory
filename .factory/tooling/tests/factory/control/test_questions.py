"""Pilot answer contract scenarios."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from factory.runtime.contracts import PilotQuestion
from factory.runtime.implement_runtime import (
    NonDeliveryEvidence,
    WorkerPollAnswer,
    _attempt_address,
    _worker_question,
    acknowledge_pilot_answer,
    issue_pilot_answer,
    open_pilot_question,
    reconcile_pilot_nondelivery,
    record_pilot_answer,
)
from factory.runtime.workflow_core import Invalid, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class PilotAnswerContractTests(unittest.TestCase):
    def test_empty_worker_poll_checks_the_session_in_one_locked_snapshot(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        node = "write-label"
        fixture.start(node)
        ledger = fixture.ledger
        with ledger.locked():
            state = ledger.read()
            dispatch = state["nodes"][node]["dispatch_id"]
            ledger.save(
                state,
                "transport_requested",
                node=node,
                dispatch_id=dispatch,
                operation="prompt",
                operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
            )
        address = _attempt_address(ledger, node)
        question = open_pilot_question(ledger, node, dispatch, "Ready?")
        poll = WorkerPollAnswer(
            action="poll-answer", node_id=node, dispatch_id=dispatch, question_id=question["id"]
        )
        with (
            patch(
                "factory.isolated_runs.binding.mutation", return_value=nullcontext(address.run_id)
            ),
            patch.object(ledger, "read", wraps=ledger.read) as reads,
            patch.object(ledger, "locked", wraps=ledger.locked) as locks,
        ):
            self.assertIsNone(_worker_question(ledger, address, poll))
            reads.assert_called_once()
            locks.assert_called_once_with(wait=True)
            with self.assertRaisesRegex(Invalid, "current worker session"):
                _worker_question(ledger, replace(address, generation=address.generation + 1), poll)

    def test_answer_ack_waits_for_concurrent_ledger_writer(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        fixture.start("write-label")
        ledger = fixture.ledger
        dispatch = ledger.read()["nodes"]["write-label"]["dispatch_id"]
        question = open_pilot_question(ledger, "write-label", dispatch, "Ready?")
        record_pilot_answer(
            ledger, question["id"], "reply", "Yes", False, dispatch, question["epoch"]
        )
        issued = issue_pilot_answer(ledger, question["id"])
        assert issued is not None
        _, proof = issued
        self.addCleanup(lambda: Path(proof).unlink(missing_ok=True))
        started = Event()

        def acknowledge() -> PilotQuestion:
            started.set()
            return acknowledge_pilot_answer(
                ledger, "write-label", question["id"], "reply", dispatch, proof
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            with ledger.locked():
                pending = pool.submit(acknowledge)
                self.assertTrue(started.wait(5))
                with self.assertRaises(TimeoutError):
                    pending.result(timeout=0.2)
            self.assertEqual("accepted", pending.result(timeout=5)["delivery"])

    def test_two_attempts_keep_questions_and_acknowledgements_separate(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.batch()
        fixture.g["agents"]["other-author"] = {"role": "implementer", "profile": "implementer"}
        fixture.g["tasks"]["second"]["depends_on"] = []
        fixture.g["tasks"]["second"]["scope"] = ["lib/second.dart"]
        fixture.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
        (fixture.root / "lib/second.dart").write_text("before")
        second = next(node for node in fixture.g["nodes"] if node["id"] == "write-second")
        second.update(agent="other-author", depends_on=[], owns=["lib/second.dart"])
        fixture.init()
        fixture.start("write-label")
        ledger = fixture.ledger
        first_dispatch = ledger.read()["nodes"]["write-label"]["dispatch_id"]
        first = open_pilot_question(ledger, "write-label", first_dispatch, "First?")
        record_pilot_answer(
            ledger, first["id"], "command-first", "Yes", False, first_dispatch, first["epoch"]
        )
        issued = issue_pilot_answer(ledger, first["id"])
        assert issued is not None
        _, proof_path = issued
        self.addCleanup(lambda: Path(proof_path).unlink(missing_ok=True))
        accepted = acknowledge_pilot_answer(
            ledger, "write-label", first["id"], "command-first", first_dispatch, proof_path
        )
        self.assertEqual(accepted["delivery"], "accepted")
        ledger.finish("write-label", fixture.report("write-label"))
        fixture.start("write-second")
        second_dispatch = ledger.read()["nodes"]["write-second"]["dispatch_id"]
        self.assertNotEqual(first_dispatch, second_dispatch)
        other = open_pilot_question(ledger, "write-second", second_dispatch, "Second?")
        original_other = deepcopy(other)
        with self.assertRaisesRegex(Invalid, "Answer acknowledgement does not match"):
            acknowledge_pilot_answer(
                ledger, "write-second", first["id"], "command-first", second_dispatch, proof_path
            )
        saved = ledger.read()["pilot_questions"]
        self.assertEqual(saved[first["id"]], accepted)
        self.assertEqual(saved[other["id"]], original_other)
        with self.assertRaisesRegex(Invalid, "Answer belongs to another attempt"):
            record_pilot_answer(
                ledger, other["id"], "command-first", "Yes", False, first_dispatch, first["epoch"]
            )
        record_pilot_answer(
            ledger, other["id"], "command-second", "No", False, second_dispatch, other["epoch"]
        )
        issued = issue_pilot_answer(ledger, other["id"])
        assert issued is not None
        awaiting, second_proof = issued
        self.addCleanup(lambda: Path(second_proof).unlink(missing_ok=True))
        with self.assertRaisesRegex(Invalid, "Answer acknowledgement does not match"):
            acknowledge_pilot_answer(
                ledger, "write-label", other["id"], "command-second", first_dispatch, second_proof
            )
        self.assertEqual(ledger.read()["pilot_questions"][other["id"]], awaiting)
        second_accepted = acknowledge_pilot_answer(
            ledger, "write-second", other["id"], "command-second", second_dispatch, second_proof
        )
        self.assertEqual(second_accepted["delivery"], "accepted")
        self.assertEqual(ledger.read()["pilot_questions"][first["id"]], accepted)

    def test_answer_waits_for_exact_session_receipt(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        node_id = "write-label"
        fixture.start(node_id)
        ledger = fixture.ledger
        dispatch_id = ledger.read()["nodes"][node_id]["dispatch_id"]
        question = open_pilot_question(ledger, node_id, dispatch_id, "Choose")
        saved = record_pilot_answer(
            ledger, question["id"], "command-1", "Yes", False, dispatch_id, question["epoch"]
        )
        self.assertEqual(saved["delivery"], "saved")
        self.assertEqual(
            saved,
            record_pilot_answer(
                ledger, question["id"], "command-1", "Yes", False, dispatch_id, question["epoch"]
            ),
        )
        with self.assertRaises(Invalid):
            record_pilot_answer(
                ledger, question["id"], "command-1", "No", False, dispatch_id, question["epoch"]
            )
        issued = issue_pilot_answer(ledger, question["id"])
        assert issued is not None
        _, proof_path = issued
        self.addCleanup(lambda: Path(proof_path).unlink(missing_ok=True))
        with self.assertRaises(Invalid):
            acknowledge_pilot_answer(
                ledger, node_id, question["id"], "command-1", "other-dispatch", proof_path
            )
        self.assertEqual(ledger.read()["pilot_questions"][question["id"]]["delivery"], "unknown")
        acknowledge_pilot_answer(
            ledger, node_id, question["id"], "command-1", dispatch_id, proof_path
        )
        acknowledge_pilot_answer(
            ledger, node_id, question["id"], "command-1", dispatch_id, proof_path
        )
        self.assertEqual(ledger.read()["pilot_questions"][question["id"]]["delivery"], "accepted")

    def test_tool_response_is_issued_once_and_acknowledged_by_original_attempt(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        fixture.start("write-label")
        ledger = fixture.ledger
        dispatch_id = ledger.read()["nodes"]["write-label"]["dispatch_id"]
        question = open_pilot_question(ledger, "write-label", dispatch_id, "Choose")
        self.assertIsNone(issue_pilot_answer(ledger, question["id"]))
        record_pilot_answer(
            ledger, question["id"], "command-2", "Continue", False, dispatch_id, question["epoch"]
        )
        issued = issue_pilot_answer(ledger, question["id"])
        assert issued is not None
        delivered, proof_path = issued
        self.addCleanup(lambda: Path(proof_path).unlink(missing_ok=True))
        token = Path(proof_path).read_text(encoding="utf-8")
        self.assertEqual(delivered["answer"], "Continue")
        self.assertNotIn(token, str(ledger.read()))
        with self.assertRaises(Invalid):
            issue_pilot_answer(ledger, question["id"])
        with self.assertRaises(Invalid):
            acknowledge_pilot_answer(
                ledger, "write-label", question["id"], "command-2", "other", proof_path
            )
        acknowledge_pilot_answer(
            ledger, "write-label", question["id"], "command-2", dispatch_id, proof_path
        )
        self.assertFalse(Path(proof_path).exists())
        acknowledge_pilot_answer(
            ledger, "write-label", question["id"], "command-2", dispatch_id, proof_path
        )
        self.assertEqual(ledger.read()["pilot_questions"][question["id"]]["delivery"], "accepted")

    def test_proved_nondelivery_allows_one_new_tool_response(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        fixture.start("write-label")
        ledger = fixture.ledger
        dispatch_id = ledger.read()["nodes"]["write-label"]["dispatch_id"]
        question = open_pilot_question(ledger, "write-label", dispatch_id, "Choose")
        record_pilot_answer(
            ledger, question["id"], "command-3", "Continue", False, dispatch_id, question["epoch"]
        )
        issued = issue_pilot_answer(ledger, question["id"])
        assert issued is not None
        before, old_path = issued
        self.addCleanup(lambda: Path(old_path).unlink(missing_ok=True))

        class ControlledObserver:
            def observe(self, candidate: PilotQuestion) -> NonDeliveryEvidence | None:
                return NonDeliveryEvidence(
                    candidate["id"],
                    candidate["command_id"],
                    candidate["dispatch_id"],
                    candidate["epoch"],
                    candidate["receipt_hash"],
                    "fixture-withheld-output",
                )

        self.assertTrue(reconcile_pilot_nondelivery(ledger, question["id"], ControlledObserver()))
        self.assertFalse(Path(old_path).exists())
        replacement = issue_pilot_answer(ledger, question["id"])
        assert replacement is not None
        after, new_path = replacement
        self.addCleanup(lambda: Path(new_path).unlink(missing_ok=True))
        self.assertNotEqual(before["receipt_hash"], after["receipt_hash"])
        with self.assertRaises(Invalid):
            issue_pilot_answer(ledger, question["id"])
