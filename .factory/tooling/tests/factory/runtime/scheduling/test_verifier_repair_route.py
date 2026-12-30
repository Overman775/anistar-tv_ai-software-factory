"""Confirmed final acceptance defects return to the responsible assignment."""

import unittest

import pytest

from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class VerifierRepairRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        self.fixture.enable_verifier()
        self.fixture.config["implement"] = {"review_launch": "disabled"}

    def submit(self, status: str, *, finding_owner: str | None = None) -> None:
        f = self.fixture
        state = f.init()
        for node in state["graph"]["nodes"]:
            if node.get("owns"):
                f.start(node["id"])
                f.ledger.finish(node["id"], f.report(node["id"]))
        self.assertEqual("PASS", f.verify()["outcome"])
        self.submit_verifier("verifier-label", status, finding_owner=finding_owner)

    def submit_verifier(
        self,
        node_id: str,
        status: str,
        *,
        finding_owner: str | None = None,
        finding_task: str | None = None,
    ) -> None:
        f = self.fixture
        f.start(node_id)
        packet = f.ledger.packet(node_id)
        requirements = packet["verifier_requirements"]
        assessments = {
            key: {
                "source": requirement["source"],
                "status": status,
                "observation": "The customer history must show the same refund.",
                "evidence": ["lib/example.dart:1"] if status == "defect" else [],
            }
            for key, requirement in requirements.items()
        }
        findings = []
        if finding_owner is not None:
            findings.append(
                {
                    "id": "REV-1",
                    "status": "open",
                    "blocking": True,
                    "owner_role": "implementer",
                    "owner_node_id": finding_owner,
                    "summary": "The refund leaves customer history unchanged.",
                    "evidence": "lib/example.dart:1",
                    **({"task_id": finding_task} if finding_task is not None else {}),
                }
            )
        report = f.report(
            node_id,
            "FAIL" if status == "defect" else "BLOCKED",
            stage_result="FAIL_CODE" if status == "defect" else "EVIDENCE_MISSING",
            verifier_assessments=assessments,
            findings=findings,
        )
        report.pop("evidence")
        f.ledger.finish(node_id, report)

    def add_second_write_assignment(self) -> None:
        f = self.fixture
        path = "lib/other.dart"
        (f.root / path).write_text("other", encoding="utf-8")
        f.g["tasks"]["label"]["scope"].append(path)
        writer = dict(f.g["nodes"][0], id="write-other", owns=[path])
        f.g["nodes"].insert(1, writer)
        next(n for n in f.g["nodes"] if n["id"] == "verify-label")["depends_on"].append(
            "write-other"
        )

    def accept_integration_predecessors(self) -> None:
        f = self.fixture
        f.g["agents"]["author"]["profile"] = "senior-implementer"
        f.config["_defaults"]["implementer"] = "senior-implementer"
        f.batch()
        path = "lib/second.dart"
        (f.root / path).write_text("second", encoding="utf-8")
        f.g["tasks"]["second"]["scope"] = [path]
        f.g["tasks"]["integrated"]["scope"].append(path)
        next(n for n in f.g["nodes"] if n["id"] == "write-second")["owns"] = [path]
        f.init()
        for task in ("label", "second"):
            key = f"write-{task}"
            f.start(key)
            f.ledger.finish(key, f.report(key))
            self.assertEqual("PASS", f.verify(f"verify-{task}")["outcome"])
            f.ledger.accept(f"accept-{task}")
        self.assertEqual("PASS", f.verify("verify-all")["outcome"])
        f.start("review-all")
        f.ledger.finish("review-all", f.report("review-all", verdict="APPROVE"))

    @pytest.mark.level("integration")
    def test_confirmed_defect_retries_author_with_exact_evidence_and_existing_budget(self) -> None:
        self.submit("defect")
        ledger = self.fixture.ledger
        state = ledger.read()
        report_ref = state["nodes"]["verifier-label"]["report_ref"]
        author_dispatch = state["nodes"]["write-label"]["dispatch_id"]
        ref_dispatch = report_ref["dispatch_id"]
        status = ledger.next_actions()
        self.assertEqual(
            status["repair_routes"]["verifier-label"],
            [
                {
                    "action": "retry",
                    "node_id": "write-label",
                    "dispatch_id": author_dispatch,
                    "stage": "review",
                    "evidence": report_ref,
                }
            ],
        )
        handoff = status["handoffs"]["verifier-label"][0]
        self.assertEqual(
            (handoff["role"], handoff["node_id"], handoff["source"]),
            ("implementer", "write-label", report_ref),
        )
        self.assertNotIn("accept-label", status["acceptance"])
        with self.assertRaisesRegex(Invalid, "active repair route"):
            ledger.retry(
                "verifier-label", "review", "Repeat", "Stopped", expected_dispatch=ref_dispatch
            )
        with self.assertRaisesRegex(Invalid, "active repair route"):
            ledger.retry(
                "write-label",
                "review",
                "Repair missing history",
                "Verifier completed",
                expected_dispatch=author_dispatch,
                evidence_dispatch=author_dispatch,
            )
        self.assertEqual(state, ledger.read())
        ledger.retry(
            "write-label",
            "review",
            "Repair missing history",
            "Verifier completed",
            expected_dispatch=author_dispatch,
            evidence_dispatch=ref_dispatch,
        )
        repaired = ledger.read()
        self.assertEqual(RepairBudget(repaired, "label").used, 0)
        self.assertEqual(repaired["nodes"]["write-label"]["status"], "pending")
        self.assertEqual(repaired["nodes"]["verifier-label"]["status"], "pending")
        self.assertEqual(repaired["report_index"][ref_dispatch], report_ref)
        self.assertIn("write-label", ledger.next_actions()["runnable"])
        self.fixture.claim("write-label")
        self.assertEqual(RepairBudget(ledger.read(), "label").used, 1)

    @pytest.mark.level("integration")
    def test_confirmed_defect_uses_quality_correction_for_escalating_profile(self) -> None:
        f = self.fixture
        f.g["agents"]["author"]["profile"] = "middle-implementer"
        f.config["_defaults"]["implementer"] = "middle-implementer"
        self.submit("defect")
        ledger = f.ledger
        status = ledger.next_actions()
        (target,) = status["repair_routes"]["verifier-label"]
        self.assertEqual((target["action"], target["node_id"]), ("correct", "write-label"))
        request = dict(
            author_dispatch_id=target["dispatch_id"],
            evidence_node=target["evidence"]["node_id"],
            evidence_dispatch_id=target["evidence"]["dispatch_id"],
            cause=target["stage"],
            kind="quality",
            reason="The refund leaves customer history unchanged.",
            terminal_evidence="Verifier completed and no jobs remain.",
            handoff="Read the cited defect and repair the customer history.",
        )
        correction = ledger.correct(target["node_id"], request)
        self.assertEqual(ledger.correct(target["node_id"], request), correction)
        self.assertEqual(correction["report_ref"], target["evidence"])
        self.assertEqual(RepairBudget(ledger.read(), "label").used, 0)
        f.claim("write-label")
        self.assertEqual(RepairBudget(ledger.read(), "label").used, 1)

    @pytest.mark.level("integration")
    def test_missing_evidence_offers_neither_retry_nor_repair(self) -> None:
        self.submit("missing")
        ledger = self.fixture.ledger
        status = ledger.next_actions()
        self.assertEqual(status["blockers"]["verifier-label"], "EVIDENCE_MISSING")
        self.assertNotIn("verifier-label", status["corrections"])
        self.assertNotIn("verifier-label", status["repair_routes"])
        self.assertNotIn("accept-label", status["acceptance"])
        state = ledger.read()
        with self.assertRaisesRegex(Invalid, "verifier_evidence before retry"):
            ledger.retry(
                "verifier-label",
                "review",
                "Repeat",
                "Stopped",
                expected_dispatch=state["nodes"]["verifier-label"]["dispatch_id"],
            )
        self.assertEqual(state, ledger.read())

    @pytest.mark.level("integration")
    def test_multiple_owned_assignments_without_finding_hold_for_coordinator(self) -> None:
        self.add_second_write_assignment()
        self.submit("defect")
        status = self.fixture.ledger.next_actions()
        self.assertIn("responsible", status["blockers"]["verifier-label"])
        self.assertNotIn("verifier-label", status["corrections"])
        self.assertNotIn("verifier-label", status["repair_routes"])

    @pytest.mark.level("integration")
    def test_multiple_owned_assignments_route_only_to_typed_finding_owner(self) -> None:
        f = self.fixture
        f.g["agents"]["author"]["profile"] = "senior-implementer"
        f.config["_defaults"]["implementer"] = "senior-implementer"
        self.add_second_write_assignment()
        self.submit("defect", finding_owner="write-other")
        ledger = f.ledger
        state = ledger.read()
        status = ledger.next_actions()
        (target,) = status["repair_routes"]["verifier-label"]
        self.assertEqual(
            (target["action"], target["node_id"]),
            ("correct", "write-other"),
        )
        request = dict(
            author_dispatch_id=state["nodes"]["write-label"]["dispatch_id"],
            evidence_node=target["evidence"]["node_id"],
            evidence_dispatch_id=target["evidence"]["dispatch_id"],
            cause=target["stage"],
            kind="quality",
            reason="The refund leaves customer history unchanged.",
            terminal_evidence="Verifier completed and no jobs remain.",
            handoff="Repair the explicitly assigned history defect.",
        )
        with self.assertRaisesRegex(Invalid, "confirmed defect assigned to this author"):
            ledger.correct("write-label", request)
        self.assertEqual(state, ledger.read())
        request["author_dispatch_id"] = target["dispatch_id"]
        ledger.correct(target["node_id"], request)
        updated = ledger.read()
        self.assertEqual(updated["nodes"]["write-other"]["status"], "pending")
        self.assertEqual(updated["nodes"]["write-label"]["status"], "done")
        self.assertEqual(RepairBudget(updated, "label").used, 0)

    @pytest.mark.level("integration")
    def test_integration_defect_routes_only_to_recorded_predecessor_owner(self) -> None:
        self.accept_integration_predecessors()
        self.submit_verifier(
            "verifier-integrated", "defect", finding_owner="write-label", finding_task="label"
        )
        ledger = self.fixture.ledger
        state = ledger.read()
        status = ledger.next_actions()
        (target,) = status["repair_routes"]["verifier-integrated"]
        self.assertEqual((target["action"], target["node_id"]), ("correct", "write-label"))
        self.assertEqual(target["evidence"], state["nodes"]["verifier-integrated"]["report_ref"])
        request = dict(
            author_dispatch_id=state["nodes"]["write-second"]["dispatch_id"],
            evidence_node=target["evidence"]["node_id"],
            evidence_dispatch_id=target["evidence"]["dispatch_id"],
            cause=target["stage"],
            kind="quality",
            reason="The refund leaves customer history unchanged.",
            terminal_evidence="Verifier completed and no jobs remain.",
            handoff="Repair the explicitly assigned history defect.",
        )
        with self.assertRaisesRegex(Invalid, "unresolved current finding assigned to this author"):
            ledger.correct("write-second", request)
        self.assertEqual(state, ledger.read())
        request["author_dispatch_id"] = target["dispatch_id"]
        decision = ledger.correct(target["node_id"], request)
        self.assertEqual(ledger.correct(target["node_id"], request), decision)
        self.assertEqual(decision["report_ref"], target["evidence"])
        repaired = ledger.read()
        self.assertEqual(RepairBudget(repaired, "label").used, 0)
        self.assertEqual(repaired["nodes"]["write-label"]["status"], "pending")
        self.assertEqual(repaired["nodes"]["verifier-integrated"]["status"], "pending")
        self.assertIn("write-label", ledger.next_actions()["runnable"])
        self.fixture.claim("write-label")
        self.assertEqual(RepairBudget(ledger.read(), "label").used, 1)

    @pytest.mark.level("integration")
    def test_integration_defect_without_scoped_finding_holds_for_coordinator(self) -> None:
        self.accept_integration_predecessors()
        self.submit_verifier("verifier-integrated", "defect")
        status = self.fixture.ledger.next_actions()
        self.assertIn("responsible", status["blockers"]["verifier-integrated"])
        self.assertNotIn("verifier-integrated", status["repair_routes"])
        self.assertNotIn("verifier-integrated", status["corrections"])
