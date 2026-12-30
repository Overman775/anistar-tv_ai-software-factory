"""Transition gates: real runner receipts and independent review evidence."""

from __future__ import annotations

import unittest
from copy import deepcopy
from unittest.mock import patch

import pytest
import yaml

from factory.project.contracts import ProjectData, ReviewCriterion
from factory.project.profile_io import load_profile
from factory.project.profile_rules import required_checks
from factory.runtime.transitions import checks
from factory.runtime.workflow_core import Invalid
from factory.runtime.workflow_graph import validate_graph
from tests.factory.project.fixture_policy import check, policy
from tests.factory.runtime import workflow_fixture


@pytest.mark.level("integration")
class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup)

    def install(self, data: ProjectData) -> None:
        f = self.f
        combined = {**data, "gates": [*f.config["_project"]["data"]["gates"], *data["gates"]]}
        f.fixture_profile.write_text(yaml.safe_dump(combined))
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        f.g["tasks"]["label"]["required_checks"] += required_checks(
            data, f.g["tasks"]["label"], final=True
        )

    def test_verifier_packet_and_submission_share_required_review_criteria(self) -> None:
        f = self.f
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        criterion: ReviewCriterion = {
            "id": "API",
            "lens": "system-design",
            "question": "Contract preserved?",
        }
        data: ProjectData = {
            "id": "fixture",
            "gates": [
                {
                    "id": "review-ready",
                    "at": ["implement.review"],
                    "criteria": [
                        criterion,
                        {
                            "id": "OTHER",
                            "lens": "runtime-safety",
                            "question": "Outside the task?",
                            "for": {"paths_any": ["outside/**"]},
                        },
                    ],
                }
            ],
        }
        self.install(data)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        assert f.verify()["outcome"] == "PASS"
        node = "verifier-label"
        f.start(node)
        packet = f.ledger.packet(node)
        self.assertEqual([criterion], packet["project_policy"]["review_criteria"])
        requirements = packet["verifier_requirements"]
        assessments = {
            key: {
                "source": value["source"],
                "status": "confirmed",
                "observation": "Observed on the current candidate.",
                "evidence": ["fixture:observation"],
            }
            for key, value in requirements.items()
        }
        draft = f.report(node, verifier_assessments=assessments)
        del draft["files"]
        with self.assertRaisesRegex(Invalid, "Missing required review criteria"):
            f.ledger.prepare_report(node, draft, [], submit=True)
        state = f.ledger.read()
        self.assertNotIn("submission", state["nodes"][node])
        self.assertFalse(
            any(
                event["event"] == "report_submitted" and event.get("node") == node
                for event in state["events"]
            )
        )
        draft["review_checks"] = [
            {"id": "API", "result": "PASS", "evidence": "Compared the current contract."}
        ]
        report = f.ledger.prepare_report(node, draft, [], submit=True)
        f.ledger.finish(node, report)
        self.assertEqual("done", f.ledger.read()["nodes"][node]["status"])

    def verify_setup(self, code: int = 0) -> workflow_fixture.WorkflowFixture:
        f = self.f
        data = policy([check(code=code)])
        data["gates"][0]["at"] = ["implement.verify"]
        self.install(data)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        return f

    def test_missing_receipt_blocks_verify_and_accept_then_real_pass_opens_it(self) -> None:
        f = self.verify_setup()
        node_id = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node_id]
        with (
            patch.object(checks, "engine_evidence", side_effect=InterruptedError("before gate")),
            self.assertRaisesRegex(InterruptedError, "before gate"),
        ):
            f.ledger.verify(node_id, ticket)
        state = f.ledger.read()
        self.assertEqual("running", state["nodes"][node_id]["status"])
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            f.ledger.accept("accept-label")

        node = next(n for n in state["graph"]["nodes"] if n["id"] == node_id)
        lint_id = next(k for k, v in state["executions"].items() if v["spec"]["id"] == "lint")
        missing = deepcopy(state)
        del missing["executions"][lint_id]
        blocked = checks.engine_evidence(f.ledger, missing, node, {})
        self.assertEqual("BLOCKED", blocked["outcome"])
        self.assertEqual({"lint": "Missing command receipt"}, blocked["blockers"])

        forged = deepcopy(state)
        forged["executions"][lint_id]["engine_grant"] = "0" * 64
        blocked = checks.engine_evidence(f.ledger, forged, node, {})
        self.assertEqual("BLOCKED", blocked["outcome"])
        self.assertRegex(blocked["blockers"]["lint"], "grant.*stale")
        result = f.verify()
        self.assertEqual("PASS", result["outcome"])
        self.assertEqual({"behavior", "lint"}, set(result["receipts"]))
        self.assertEqual(lint_id, result["receipts"]["lint"])
        self.assertEqual([], f.ledger.read()["nodes"]["write-label"]["report"]["checks"])
        f.ledger.accept("accept-label")

    def test_failed_command_can_record_named_failure_but_cannot_release_accept(self) -> None:
        f = self.verify_setup(code=1)
        result = f.verify()
        state = f.ledger.read()
        self.assertEqual("blocked", state["nodes"]["verify-label"]["status"])
        self.assertEqual("FAIL", result["outcome"])
        self.assertEqual("FAIL", state["executions"][result["receipts"]["lint"]]["status"])
        self.assertIn("lint", result["blockers"])
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            f.ledger.accept("accept-label")

    def test_verify_gate_rejects_stale_receipt(self) -> None:
        f = self.verify_setup()
        node_id = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node_id]
        self.assertEqual("PASS", f.verify()["outcome"])
        (f.root / "lib/example.dart").write_text("changed after checking")
        with self.assertRaisesRegex(Invalid, "stale engine verification"):
            f.ledger.verify(node_id, ticket)
        with self.assertRaisesRegex(Invalid, "stale engine verification"):
            f.ledger.accept("accept-label")

    def test_stage_command_gate_requires_reservation_at_graph_validation(self) -> None:
        f = self.f
        data = policy()
        data["gates"][0]["at"] = ["implement.verify"]
        self.install(data)
        next(n for n in f.g["nodes"] if n["stage"] == "verify")["resources"] = []
        with self.assertRaisesRegex(Invalid, "Verification needs project-checks lock"):
            validate_graph(f.g, f.config, f.root)

    def test_integrated_review_requires_criteria_before_approval_and_acceptance(self) -> None:
        f = self.f
        data: ProjectData = {
            "id": "review-policy",
            "gates": [
                {
                    "id": "review-ready",
                    "at": ["implement.review", "code-review.complete"],
                    "criteria": [
                        {"id": "API", "lens": "system-design", "question": "Contract preserved?"}
                    ],
                }
            ],
        }
        self.install(data)
        f.g["tasks"]["label"]["independent_review"] = True
        f.g["agents"]["judge"] = {"role": "judge", "profile": f.config["_roles"]["judge"][0]}
        f.g["nodes"].append(
            {
                "id": "review-label",
                "task": "label",
                "stage": "review",
                "agent": "judge",
                "depends_on": ["verify-label"],
                "owns": [],
                "resources": [],
            }
        )
        next(n for n in f.g["nodes"] if n["stage"] == "accept")["depends_on"] = ["review-label"]
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        assert f.verify()["outcome"] == "PASS"
        f.start("review-label", "independent-judge")
        with self.assertRaisesRegex(Invalid, "Missing required review"):
            f.ledger.finish("review-label", f.report("review-label", verdict="APPROVE"))
        report = f.report(
            "review-label",
            verdict="APPROVE",
            review_checks=[
                {
                    "id": "API",
                    "result": "PASS",
                    "evidence": "Compared lib/example.dart with the declared contract",
                }
            ],
        )
        f.ledger.finish("review-label", report)
        f.ledger.accept("accept-label")
        self.assertEqual(
            "PASS", f.ledger.read()["nodes"]["review-label"]["report"]["gate_results"][0]["status"]
        )


if __name__ == "__main__":
    unittest.main()
