"""Exercise parent-to-Implement intake and recovery against the ordinary workflow ledger."""

import base64
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from factory.database.provider import current_database
from factory.database.sqlite import graph_state, workflow_db
from factory.processes import improvement_child as child
from factory.processes import improvement_patch
from factory.processes.records import ProcessRun, ProcessState
from factory.review.materials import CandidateMaterial
from factory.runtime.graph_inputs import propose
from factory.runtime.retro.overview import SourceEvent, weekly_summary
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import instruction_pin, load_config
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.review.cycle_fixture import ReviewCycleFixture

from .workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class ChildHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup)
        self.root = self.fixture.root.resolve()
        self.fixture.fixture_policy += """gates:
  - id: improvement-checks
    at: [implement.verify]
    checks:
      - id: behavior
        kind: static
        level: slice
        method: Compare the registered baseline and candidate.
        execution: {argv: ['true'], cwd: ., timeout_seconds: 10}
      - id: control
        kind: static
        level: slice
        method: Run the unchanged comparison control.
        execution: {argv: ['true'], cwd: ., timeout_seconds: 10}
"""
        self.fixture.verification_commands = ()
        cfg = self.fixture.config_file(lambda raw: raw["execution"].update(workspace="shared"))
        cfg = cfg.parent.rename(self.root / ".factory") / cfg.name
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
        next(node for node in graph["nodes"] if node["stage"] == "verify")["agent"] = None
        planned = graph["tasks"]["label"]
        check = planned["required_checks"][0]
        check.pop("execution")
        check.update(
            kind="observation",
            category="acceptance",
            assessor="judge",
            id="independent-observation",
        )
        planned["project_check_inputs"] = {}
        self.child: dict[str, Any] = {
            "parent": self.parent.run_id,
            "task": path,
            "approved_files": ["lib/example.dart"],
            "case_check": "behavior",
            "control_check": "control",
            "source_sha256": digest(task.read_bytes()),
            "before": improvement_patch.capture(
                self.root, ["lib/example.dart"], task.parent / "blobs"
            ),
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

    def review_project(self, launch: str = "auto") -> ReviewCycleFixture:
        config = Path(self.parent.subject["intake"]["config"])
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
        settings["implement"] = {"review_launch": launch}
        workers = settings["agent_workers"]
        workers["verifier"] = {
            **workers["judge"],
            "role": "roles/verifier.md",
            "contract": "contracts/verifier.md",
        }
        config.write_text(yaml.safe_dump(settings), encoding="utf-8")
        self.parent.subject["config_pin"] = instruction_pin(load_config(config))
        return ReviewCycleFixture(
            self.root,
            baseline_paths=["AGENTS.md", ".factory/project/fixture.yaml", ".factory/review-rules"],
        )

    def test_local_rollback_is_the_change_for_judge_review_and_delivery(self) -> None:
        f = self.fixture
        project = self.review_project()
        file = self.root / project.edited_path
        file.write_bytes(b"before\nincorrect local rule\n")
        storage = (self.root / self.child["task"]).parent / "blobs"
        scope = self.child["approved_files"]
        self.child["before"] = improvement_patch.capture(self.root, scope, storage)
        self.start()
        f.start("write-label")
        file.write_bytes(b"before\n")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual(f.verify()["outcome"], "PASS")
        f.start("review-label")
        judge = f.ledger.packet("review-label").get("judge_evidence")
        assert judge is not None
        self.assertEqual(judge["improvement_parent"], self.parent.run_id)
        self.assertIn("-incorrect local rule", judge["diff"])
        check = f.g["tasks"]["label"]["required_checks"][0]
        f.ledger.finish(
            "review-label",
            f.report(
                "review-label",
                verdict="APPROVE",
                checks=[{**check, "result": "PASS", "evidence": "Verified removal"}],
            ),
        )
        f.ledger.sync_review("verifier-label")
        binding = f.ledger.read()["review_bindings"]["verifier-label"]
        review = current_database().processes.get(self.root, binding["review_id"])
        local = review.subject["manifest"]["local_snapshot"]
        after = improvement_patch.capture(self.root, scope, storage)
        patch_bytes = improvement_patch.diff(
            self.root, project.base_sha, self.child["before"], after, storage
        )
        self.assertEqual(patch_bytes, judge["diff"].encode())
        self.assertEqual(patch_bytes, base64.b64decode(local["diff_base64"]))
        self.assertEqual(review.subject["tool_revision"], project.base_sha)
        material = CandidateMaterial(review, self.root)
        self.assertEqual(
            material.text(project.edited_path, "old"), "before\nincorrect local rule\n"
        )
        self.assertEqual(material.text(project.edited_path, "new"), "before\n")
        f.ledger.sync_review("verifier-label")
        self.assertEqual(binding, f.ledger.read()["review_bindings"]["verifier-label"])
        self.assertEqual(project.head_sha(), project.base_sha)
        self.assertEqual(self.start()["run_id"], self.child["run_id"])
        state = f.ledger.read()
        # Bind the stored Review snapshot in an in-memory archive fixture.
        state["review_bindings"]["verifier-label"]["report"] = {
            "review_id": review.run_id,
            "snapshot_id": local["id"],
            "sha256": "a" * 64,
            "version": 1,
        }
        child._require_reviewed_files(self.root, state, after)
        nodes = state["graph"]["nodes"]
        first = next(n for n in nodes if n["id"] == "verifier-label")
        nodes.append({**first, "id": "second-verifier", "depends_on": [first["id"]]})
        next(n for n in nodes if n["stage"] == "accept")["depends_on"] = ["second-verifier"]
        with self.assertRaisesRegex(Invalid, "Missing final child Review: second-verifier"):
            child._require_reviewed_files(self.root, state, after)
        bindings = state["review_bindings"]
        bindings["second-verifier"] = bindings[first["id"]].copy()
        child._require_reviewed_files(self.root, state, after)
        bindings["second-verifier"]["snapshot_id"] = "b" * 64
        with self.assertRaisesRegex(Invalid, "modes differ"):
            child._require_reviewed_files(self.root, state, after)
        bindings["second-verifier"]["snapshot_id"] = local["id"]
        file.chmod(0o755)
        drift = improvement_patch.capture(self.root, scope, storage)
        with self.assertRaisesRegex(Invalid, "modes differ"):
            child._require_reviewed_files(self.root, state, drift)

    def test_manual_review_requires_the_same_start_as_its_git_comparison(self) -> None:
        project = self.review_project("manual")
        storage = (self.root / self.child["task"]).parent / "blobs"
        scope = self.child["approved_files"]
        self.child["before"] = improvement_patch.capture(self.root, scope, storage)
        with self.assertRaisesRegex(Invalid, "Manual Review requires"):
            self.start()
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))
        (self.root / project.edited_path).write_bytes(b"before\n")
        self.child["before"] = improvement_patch.capture(self.root, scope, storage)
        self.assertEqual(self.start()["action"], "follow-implement")

    def test_ordinary_implement_with_same_local_task_is_not_a_lost_child(self) -> None:
        config = load_config(Path(self.parent.subject["intake"]["config"]))
        self.fixture.ledger.init(self.fixture.g, config)
        self.assertNotIn("improvement_start", self.fixture.ledger.read())
        with self.assertRaisesRegex(Invalid, "Another Implement"):
            self.start()
        # Cancellation is permitted after a handler upgrade. A prior live child
        # can lack the new field, even when its init response was lost.
        with self.assertRaisesRegex(Invalid, "Stop the active Implement"):
            child.cancel_reservation(self.root, self.parent, "Owner requested stop")
        self.fixture.ledger.archive("cancelled", "Unbound source")
        self.fixture.ledger.clean()
        with self.assertRaisesRegex(Invalid, "without its approved start"):
            self.start()
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))

    def test_original_scope_is_fixed_across_child_revisions(self) -> None:
        self.start()
        with self.assertRaisesRegex(Invalid, "exact approved scope"):
            self.fixture.ledger.expand_scope("label", ["unrelated.txt"], "more work")
        self.assertEqual(
            self.fixture.ledger.read()["graph"]["tasks"]["label"]["scope"],
            self.child["approved_files"],
        )

    def test_mode_change_before_child_intake_requires_new_approval(self) -> None:
        file = self.root / "lib/example.dart"
        file.chmod(file.stat().st_mode ^ 0o100)
        with self.assertRaisesRegex(Invalid, "Candidate changed"):
            self.start()
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))

    def test_missing_file_is_distinct_from_a_directory_at_child_intake(self) -> None:
        file = self.root / "lib/example.dart"
        file.unlink()
        storage = (self.root / self.child["task"]).parent / "blobs"
        self.child["before"] = improvement_patch.capture(
            self.root, self.child["approved_files"], storage
        )
        file.mkdir()
        with self.assertRaisesRegex(Invalid, "Expected an approved file"):
            self.start()
        self.assertFalse(self.fixture.ledger.runs.has_current(self.root))

    def test_cancel_rejects_a_live_child_even_if_its_start_response_was_lost(self) -> None:
        started = self.start()
        del self.child["run_id"]
        with self.assertRaisesRegex(Invalid, started["run_id"]):
            child.cancel_reservation(self.root, self.parent, "Owner requested stop")
        self.assertEqual(self.fixture.ledger.read()["status"], "active")

    def test_pending_shared_close_keeps_checkout_fenced_without_displacing_accepted_child(
        self,
    ) -> None:
        accepted = self.start()
        self.fixture.ledger.archive("cancelled", "Accepted recovery control")
        self.fixture.ledger.clean()
        other = self.fixture.init()["run_id"]
        self.fixture.ledger.archive("cancelled", "Runtime stopped before Control acceptance")
        with workflow_db.database(self.root) as db:
            # Model the sealed Shared window on this synthetic same-file store.
            db.execute("UPDATE runs SET origin='managed' WHERE run_id=?", (other,))
            db.execute(
                "UPDATE runs SET sha256=? WHERE run_id=?", (graph_state.seal(db, other), other)
            )
        self.assertTrue(self.fixture.ledger.runs.has_current(self.root))
        del self.child["run_id"]
        with patch.object(Ledger, "init", side_effect=AssertionError("second init")):
            with self.assertRaisesRegex(Invalid, "awaits accepted history"):
                self.start()
            project = self.fixture.config["_project"]["data"]["id"]
            [entry] = self.fixture.ledger.history.census(self.root, project).events
            self.assertEqual(entry.run_id, accepted["run_id"])
            self.assertEqual(
                weekly_summary(
                    [entry],
                    SourceEvent(
                        run_id="later",
                        sequence=entry.sequence + 1,
                        at=entry.at + 1,
                        kind="archived",
                        reference="later/events/0",
                    ),
                )["counts"],
                {"archived": 1},
            )
            with workflow_db.database(self.root) as db:
                db.execute("UPDATE runs SET current=0 WHERE run_id=?", (other,))
            self.assertEqual(self.start(), accepted)
        with workflow_db.read_only(), workflow_db.database(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone(), (2,))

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
