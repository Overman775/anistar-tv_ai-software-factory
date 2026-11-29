"""Exercise parent-to-Implement intake and recovery against the ordinary workflow ledger."""

import unittest
from copy import deepcopy
from typing import Any

from factory.processes import improvement_child as child
from factory.processes.records import ProcessRun, ProcessState
from factory.runtime.graph_inputs import propose
from factory.runtime.workflow_config import instruction_pin, load_config
from factory.runtime.workflow_core import Invalid, digest

from .workflow_fixture import WorkflowFixture


class ChildHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup)
        self.root = self.fixture.root.resolve()
        cfg = self.fixture.config_file(lambda raw: raw["execution"].update(workspace="shared"))
        self.parent = ProcessRun(
            process="self-improvement",
            run_id="parent-test",
            definitions={},
            handlers={},
            revision=1,
            state=ProcessState(phase="implementation"),
            subject={
                "intake": {"repository": str(self.root), "config": str(cfg)},
                "config_pin": instruction_pin(load_config(cfg)),
            },
        )
        self.fixture.require_fixture_review()
        graph = self.fixture.g
        source = graph["sources"]["request"]
        source.pop("text")
        path = ".factory/memory/self-improvement/parent-test/task.md"
        task = self.root / path
        task.parent.mkdir(parents=True)
        task.write_text("Correct the observed label and preserve other labels.\n")
        source.update(path=path, kind="local_task", execution_mode="single_task")
        checks = graph["tasks"]["label"]["required_checks"]
        checks.append(dict(deepcopy(checks[0]), id="control"))
        self.child: dict[str, Any] = {
            "task": path,
            "approved_files": ["lib/example.dart"],
            "case_check": "behavior",
            "control_check": "control",
            "source_sha256": digest(task.read_bytes()),
            "before": {"lib/example.dart": {"sha256": digest(b"before")}},
        }
        self.parent.state.facts["child"] = self.child

    def start(self) -> dict[str, Any]:
        return child.advance(
            self.root,
            self.parent,
            {"action": "start", "proposal": propose(self.root, self.fixture.g)},
        )

    def test_recovers_live_child_and_its_archived_identity_after_clean(self) -> None:
        first = self.start()
        self.assertEqual("follow-implement", first["action"])
        del self.child["run_id"]
        self.assertEqual(self.start(), first)
        self.fixture.ledger.archive("cancelled", "Recovery control")
        self.fixture.ledger.clean()
        del self.child["run_id"]
        self.assertEqual(self.start(), first)
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))

    def test_cancel_rejects_a_live_child_even_if_its_start_response_was_lost(self) -> None:
        started = self.start()
        del self.child["run_id"]
        with self.assertRaisesRegex(Invalid, started["run_id"]):
            child.cancel_reservation(self.root, self.parent, "Owner requested stop")
        self.assertEqual(self.fixture.ledger.read()["status"], "active")

    def test_collect_requires_the_prediction_for_the_measured_edition(self) -> None:
        from unittest.mock import patch

        from factory.processes import improvement_patch

        self.start()
        state = self.fixture.ledger.read()
        state["status"] = "completed"
        measured = {"lib/example.dart": {"sha256": digest(b"verified edition")}}
        self.child["predictions"] = [
            {"files": {"lib/example.dart": digest(b"earlier edition")}, "at": 3},
            {"files": {"lib/example.dart": measured["lib/example.dart"]["sha256"]}, "at": 10},
        ]
        collect = child.Collect(
            action="collect",
            baseline="b",
            candidate="c",
            original_control="x",
            candidate_control="y",
        )
        with (
            patch.object(child, "current_database") as database,
            patch.object(improvement_patch, "capture", return_value=measured),
            patch.object(
                child,
                "_observed",
                side_effect=[
                    ("FAIL", "problem", 1),
                    ("PASS", "problem", 4),
                    ("PASS", "control", 2),
                    ("PASS", "control", 5),
                ],
            ),
        ):
            database.return_value.history.archived_state.return_value = state
            with self.assertRaisesRegex(Invalid, "prediction for the tested candidate"):
                child._collect(self.root, self.parent, self.child, collect)

    def test_negative_comparisons_close_with_receipts_and_no_publication(self) -> None:
        from unittest.mock import patch

        from factory.processes import improvement_patch

        self.start()
        state = self.fixture.ledger.read()
        state["status"] = "cancelled"
        measured = {"lib/example.dart": {"sha256": digest(b"tested edition")}}
        self.child.update(
            finding="f",
            attempt="a",
            predictions=[{"files": {"lib/example.dart": digest(b"tested edition")}, "at": 3}],
        )
        self.parent.subject["variant"] = "test"
        collect = {
            "action": "collect",
            "baseline": "b",
            "candidate": "c",
            "original_control": "x",
            "candidate_control": "y",
        }
        for candidate, neighbor, expected in [
            ("FAIL", "PASS", "no-effect"),
            ("PASS", "FAIL", "regression"),
            ("BLOCKED", "PASS", "blocked"),
        ]:
            with (
                self.subTest(expected=expected),
                patch.object(child, "current_database") as database,
                patch.object(improvement_patch, "capture", return_value=measured),
                patch.object(
                    child,
                    "_observed",
                    side_effect=[
                        ("FAIL", "case", 1),
                        (candidate, "case", 4),
                        ("PASS", "control", 2),
                        (neighbor, "control", 5),
                    ],
                ),
            ):
                database.return_value.history.archived_state.return_value = state
                database.return_value.history.verify_history.return_value = 7
                result = child.advance(self.root, self.parent, collect)
                self.assertEqual(result["outcome"], expected)
                self.assertIsNone(result["judge_dispatch"])
                self.assertEqual(result["receipts"]["candidate"], "c")
                self.assertNotIn("patch", result)
                self.assertEqual(
                    (self.parent.state.phase, self.parent.state.terminal), ("finished", "completed")
                )
                update = database.return_value.retro.update_attempt.call_args.args[-1]
                self.assertEqual(
                    (update.status, update.evidence), ("failed", f"{state['run_id']}/checks/c")
                )

    def test_scope_preimage_and_source_are_checked_before_start(self) -> None:
        self.fixture.g["tasks"]["label"]["scope"].append("unrelated.txt")
        with self.assertRaisesRegex(Invalid, "scope"):
            self.start()
        self.fixture.g["tasks"]["label"]["scope"].remove("unrelated.txt")
        (self.root / "lib/example.dart").write_text("different")
        with self.assertRaisesRegex(Invalid, "Candidate changed"):
            self.start()
        (self.root / self.child["task"]).write_text("different")
        with self.assertRaisesRegex(Invalid, "task changed"):
            self.start()
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))
