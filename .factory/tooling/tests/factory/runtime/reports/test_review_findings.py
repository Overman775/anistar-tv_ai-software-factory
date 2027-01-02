"""Review history through the real ledger, including retries and session changes."""

from __future__ import annotations

import json
import os
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
import yaml

from factory.adapters.acpx_adapter import prepare_prompt
from factory.project.contracts import ProjectData
from factory.project.profile_io import load_profile
from factory.project.profile_rules import required_checks
from factory.runtime.contracts import agent_key
from factory.runtime.reports import review_findings
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.workflow_core import Invalid, snapshot
from factory.runtime.workflow_query import explain
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite

_TOOLS = Path(__file__).resolve().parents[4] / "bin"


class FindingScenario(unittest.TestCase):
    f: workflow_fixture.WorkflowFixture

    def setUp(self) -> None:
        self.finding = dict(
            id="REV-1",
            status="open",
            blocking=True,
            owner_role="implementer",
            summary="Incorrect label",
            evidence="Reproduction",
        )

    def work(self, updates: list[dict[str, Any]] | None = None) -> None:
        f = self.f
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label", finding_updates=updates or []))
        self.assertEqual("PASS", f.verify("verify-label")["outcome"])

    def review(
        self,
        findings: list[dict[str, Any]],
        outcome: str = "FAIL",
        verdict: str = "NEEDS_WORK",
        handle: str = "reviewer-session",
    ) -> None:
        f = self.f
        f.start("review-label", handle)
        f.ledger.finish(
            "review-label", f.report("review-label", outcome, findings=findings, verdict=verdict)
        )

    def discovered(self) -> None:
        self.work()
        self.review([self.finding])

    def retry_work(self) -> None:
        self.f.ledger.retry("write-label", "review", "Correct finding", "All workers stopped")
        self.work([dict(id="REV-1", status="ready", evidence="Changed label")])


class ReviewFindingTests(FindingScenario):
    def setUp(self) -> None:
        super().setUp()
        self.f = f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.g["tasks"]["label"].update(independent_review=True, risk="moderate", kind="feature")
        f.g["agents"]["reviewer"] = dict(role="judge", profile="judge")
        f.g["nodes"].append(
            dict(
                id="review-label",
                task="label",
                stage="review",
                agent="reviewer",
                depends_on=["verify-label"],
                owns=[],
                resources=["project-checks"],
            )
        )
        f.g["nodes"][2]["depends_on"] = ["review-label"]
        f.init()

    @pytest.mark.level("integration")
    def test_full_lifecycle_accept_and_history(self) -> None:
        self.discovered()
        self.retry_work()
        self.review(
            [dict(id="REV-1", status="fixed", evidence="Verified corrected label")],
            "PASS",
            "APPROVE",
        )
        self.f.ledger.accept("accept-label")
        item = self.f.ledger.read()["review_findings"]["label"]["REV-1"]
        self.assertEqual(["open", "ready", "fixed"], [x["status"] for x in item["history"]])
        self.f.ledger.archive("completed", "done")
        self.f.ledger.clean()

    @pytest.mark.level("integration")
    def test_correction_requires_ready_before_verification(self) -> None:
        f = self.f
        self.finding["id"] = "REV-10"
        self.discovered()
        f.ledger.retry("write-label", "review", "Correct finding", "All workers stopped")
        f.start("write-label")
        before = f.ledger.read()
        self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])
        for updates, error in (
            (None, r"label:REV-10.*finding_updates.*ready"),
            (
                [{"id": "REV-10", "task_id": "other", "status": "ready", "evidence": "Proof"}],
                "Finding task",
            ),
            ([{"id": "REV-10", "status": "ready"}], r"finding_updates.*evidence"),
            (
                [{"id": "REV-10", "status": "fixed", "evidence": "Proof"}],
                r"finding_updates.*status",
            ),
            (
                [dict(id="REV-10", status="ready", evidence="Proof")] * 2,
                "Invalid/duplicate review finding ID",
            ),
        ):
            with self.subTest(updates=updates):
                report = f.report("write-label")
                if updates is not None:
                    report["finding_updates"] = updates
                draft = {key: value for key, value in report.items() if key != "files"}
                with self.assertRaisesRegex(Invalid, error):
                    f.ledger.prepare_report("write-label", draft, [], submit=True)
                with self.assertRaisesRegex(Invalid, error):
                    f.ledger.finish("write-label", report)
                self.assertEqual(before, f.ledger.read())
                self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])

        report = f.report(
            "write-label",
            finding_updates=[dict(id="REV-10", status="ready", evidence="Changed label")],
        )
        draft = {key: value for key, value in report.items() if key != "files"}
        prepared = f.ledger.prepare_report("write-label", draft, [], submit=True)
        self.assertEqual(prepared, f.ledger.prepare_report("write-label", draft, [], submit=True))
        self.assertEqual(before["review_findings"], f.ledger.read()["review_findings"])
        f.ledger.finish("write-label", prepared)
        f.ledger.finish("write-label", prepared)
        after = f.ledger.read()
        self.assertEqual(before["counters"], after["counters"])
        item = after["review_findings"]["label"]["REV-10"]
        self.assertEqual(["open", "ready"], [event["status"] for event in item["history"]])
        self.assertIn("verify-label", f.ledger.next_actions()["verification_tickets"])
        self.assertEqual("PASS", f.verify("verify-label")["outcome"])
        self.review(
            [dict(id="REV-10", status="fixed", evidence="Independent recheck passed")],
            "PASS",
            "APPROVE",
        )
        finished = f.ledger.read()
        self.assertEqual("fixed", finished["review_findings"]["label"]["REV-10"]["status"])
        self.assertEqual(
            before["nodes"]["verify-label"]["attempt"] + 1,
            finished["nodes"]["verify-label"]["attempt"],
        )

    @pytest.mark.level("integration")
    def test_failed_repair_keeps_assigned_finding_on_next_retry(self) -> None:
        f = self.f
        self.finding["id"] = "REV-10"
        self.discovered()
        f.ledger.retry("write-label", "review", "Correct REV-10", "All workers stopped")
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label", "FAIL", stage_result="FAIL_CODE"))
        f.ledger.retry("write-label", "tests", "Retry failing repair", "All workers stopped")
        f.start("write-label")

        before = f.ledger.read()
        report = f.report("write-label")
        draft = {key: value for key, value in report.items() if key != "files"}
        with self.assertRaisesRegex(Invalid, r"label:REV-10.*finding_updates.*ready"):
            f.ledger.prepare_report("write-label", draft, [], submit=True)
        with self.assertRaisesRegex(Invalid, r"label:REV-10.*finding_updates.*ready"):
            f.ledger.finish("write-label", report)
        self.assertEqual(before, f.ledger.read())
        self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])

        report["finding_updates"] = [dict(id="REV-10", status="ready", evidence="Corrected label")]
        f.ledger.finish("write-label", report)
        after = f.ledger.read()
        self.assertEqual(before["counters"], after["counters"])
        self.assertEqual("ready", after["review_findings"]["label"]["REV-10"]["status"])
        self.assertIn("verify-label", f.ledger.next_actions()["verification_tickets"])

    @pytest.mark.level("integration")
    def test_ready_is_not_closed(self) -> None:
        self.discovered()
        self.retry_work()
        with self.assertRaisesRegex(Invalid, "omitted"):
            self.review([], "PASS", "APPROVE")

    @pytest.mark.level("integration")
    def test_author_cannot_self_close(self) -> None:
        self.discovered()
        f = self.f
        f.ledger.retry("write-label", "review", "fix", "stopped")
        f.start("write-label")
        with self.assertRaisesRegex(Invalid, r"finding_updates.*status"):
            f.ledger.finish(
                "write-label",
                f.report(
                    "write-label",
                    finding_updates=[dict(id="REV-1", status="fixed", evidence="trust me")],
                ),
            )

    @pytest.mark.level("integration")
    def test_reviewer_cannot_skip_fix_handoff(self) -> None:
        self.discovered()
        self.f.ledger.retry("review-label", "review", "Reconsider the finding", "Reviewer stopped")
        with self.assertRaisesRegex(Invalid, "handed off"):
            self.review([dict(id="REV-1", status="fixed", evidence="fixed")], "PASS", "APPROVE")

    @pytest.mark.level("integration")
    def test_dismissal_requires_evidence(self) -> None:
        self.discovered()
        self.f.ledger.retry("review-label", "review", "Reconsider the finding", "Reviewer stopped")
        before = self.f.ledger.read()["review_findings"]
        with self.assertRaisesRegex(Invalid, "needs evidence"):
            self.review([dict(id="REV-1", status="dismissed")], "PASS", "APPROVE")
        self.assertEqual(self.f.ledger.read()["review_findings"], before)

    @pytest.mark.level("integration")
    def test_reasoned_dismissal_is_allowed(self) -> None:
        self.discovered()
        self.f.ledger.retry("review-label", "review", "Reconsider the finding", "Reviewer stopped")
        self.review(
            [
                dict(
                    id="REV-1",
                    status="dismissed",
                    evidence="Requirement explicitly allows this label",
                )
            ],
            "PASS",
            "APPROVE",
        )
        self.f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_cannot_lower_severity(self) -> None:
        self.discovered()
        self.f.ledger.retry("review-label", "review", "Reconsider the finding", "Reviewer stopped")
        before = self.f.ledger.read()["review_findings"]
        with self.assertRaisesRegex(Invalid, "severity"):
            self.review(
                [dict(id="REV-1", status="dismissed", blocking=False, evidence="skip")],
                "PASS",
                "APPROVE",
            )
        self.assertEqual(self.f.ledger.read()["review_findings"], before)

    @pytest.mark.level("integration")
    def test_session_change_preserves_packet_findings(self) -> None:
        self.discovered()
        f = self.f
        f.ledger.replace_session("author", "replace", "stopped", "REV-1 open")
        f.ledger.replace_session("reviewer", "replace", "stopped", "REV-1 open")
        f.ledger.retry("write-label", "review", "Correct finding", "All workers stopped")
        f.start("write-label", "new-author")
        correction = f.ledger.packet("write-label")
        self.assertEqual("open", correction["review_findings"]["REV-1"]["status"])
        self.assertIn(
            "review-findings.md", {Path(item["path"]).name for item in correction["instructions"]}
        )
        f.ledger.finish(
            "write-label",
            f.report(
                "write-label",
                finding_updates=[dict(id="REV-1", status="ready", evidence="Changed")],
            ),
        )
        self.assertEqual("PASS", f.verify()["outcome"])
        f.claim("review-label")
        packet = f.ledger.packet("review-label")
        self.assertEqual("ready", packet["review_findings"]["REV-1"]["status"])
        self.assertNotIn("history", packet["review_findings"]["REV-1"])
        self.assertIn(
            "review-findings.md", {Path(item["path"]).name for item in packet["instructions"]}
        )
        f.ledger.bind("review-label", "new-reviewer", "gpt-6.1-sol")
        with self.assertRaisesRegex(Invalid, "omitted"):
            f.ledger.finish(
                "review-label", f.report("review-label", verdict="APPROVE", findings=[])
            )

    @pytest.mark.level("integration")
    def test_revision_preserves_findings(self) -> None:
        self.discovered()
        f = self.f
        g = deepcopy(f.ledger.read()["graph"])
        g["tasks"]["label"]["reason"] = "Expanded diagnosis"
        f.ledger.revise(g, "diagnosis")
        self.assertEqual("open", f.ledger.read()["review_findings"]["label"]["REV-1"]["status"])

    @pytest.mark.level("integration")
    def test_contradictory_report_rejected(self) -> None:
        f = self.f
        f.start("write-label")
        report = f.report("write-label", stage_result="FAIL_CODE")
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Contradictory stage_result/outcome"):
            f.ledger.finish("write-label", report)
        self.assertEqual(f.ledger.read(), before)

    @pytest.mark.level("integration")
    def test_duplicate_id_rejected_even_on_failed_review(self) -> None:
        self.work()
        before = self.f.ledger.read().get("review_findings", {})
        with self.assertRaisesRegex(Invalid, "duplicate"):
            self.review([self.finding, self.finding])
        self.assertEqual(self.f.ledger.read().get("review_findings", {}), before)

    @pytest.mark.level("integration")
    def test_closed_resolution_is_bound_to_files_source_and_revision(self) -> None:
        self.discovered()
        self.retry_work()
        self.review([dict(id="REV-1", status="fixed", evidence="checked")], "PASS", "APPROVE")
        f = self.f
        s = f.ledger.read()
        files = snapshot(f.root, s["graph"]["tasks"]["label"]["scope"])
        source = s["graph"]["sources"]["request"]["hash"]
        for changed_files, changed_source, revision in [
            (dict(files, extra="changed"), source, s["revision"]),
            (files, "new-source", s["revision"]),
            (files, source, s["revision"] + 1),
        ]:
            changed = deepcopy(s)
            changed["revision"] = revision
            with self.assertRaisesRegex(ValueError, "Stale"):
                review_findings.gate(changed, "label", changed_files, changed_source)

    @pytest.mark.level("integration")
    def test_reintake_retains_open_findings(self) -> None:
        self.discovered()
        f = self.f
        g = deepcopy(f.ledger.read()["graph"])
        g["sources"]["request"]["text"] = "Updated authorized label request"
        f.ledger.reintake(g, "changed source", "user request")
        self.assertEqual("open", f.ledger.read()["review_findings"]["label"]["REV-1"]["status"])

    @pytest.mark.level("integration")
    def test_new_finding_cannot_arrive_already_closed(self) -> None:
        self.work()
        before = self.f.ledger.read().get("review_findings", {})
        self.finding["status"] = "fixed"
        with self.assertRaisesRegex(Invalid, "start open"):
            self.review([self.finding], "PASS", "APPROVE")
        self.assertEqual(self.f.ledger.read().get("review_findings", {}), before)

    @pytest.mark.level("integration")
    def test_reopened_finding_is_not_lost(self) -> None:
        self.discovered()
        self.retry_work()
        self.review([dict(id="REV-1", status="fixed", evidence="checked")], "PASS", "APPROVE")
        f = self.f
        f.ledger.retry("review-label", "review", "regression found", "stopped")
        self.review([dict(id="REV-1", status="open", evidence="reproduces again")])
        self.assertEqual("open", f.ledger.read()["review_findings"]["label"]["REV-1"]["status"])

    @pytest.mark.level("integration")
    def test_acp_packet_gets_task_findings_without_history(self) -> None:
        self.discovered()
        other = workflow_fixture.WorkflowFixture(self.addCleanup)
        other.fake_acp()
        other.init()
        state = other.ledger.read()
        state["review_findings"] = deepcopy(self.f.ledger.read()["review_findings"])
        state["review_findings"]["unrelated-task"] = {
            "REV-99": deepcopy(state["review_findings"]["label"]["REV-1"])
        }
        overwrite(other.ledger, state)
        other.claim("write-label")
        from factory.runtime.history.document import render

        prompt = Path(prepare_prompt(other.ledger, "write-label")["prompt"])
        envelope = other.stored_packet("write-label")
        self.assertEqual(render(envelope), prompt.read_bytes())
        self.assertEqual(["REV-1"], list(envelope["review_findings"]))
        self.assertNotIn("history", envelope["review_findings"]["REV-1"])
        self.assertTrue(
            any(
                Path(item["path"]).name == "review-findings.md" for item in envelope["instructions"]
            )
        )

    @pytest.mark.level("integration")
    def test_engine_recheck_does_not_acquire_judge_closure_authority(self) -> None:
        self.discovered()
        self.retry_work()
        f = self.f
        self.assertEqual(
            "PASS", f.ledger.read()["nodes"]["verify-label"]["engine_verification"]["outcome"]
        )
        item = f.ledger.read()["review_findings"]["label"]["REV-1"]
        self.assertEqual("ready", item["status"])
        self.assertEqual("review-label", item["reviewed"]["node_id"])
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_nonblocking_note_does_not_block(self) -> None:
        self.work()
        self.finding["blocking"] = False
        self.review([self.finding], "PASS", "APPROVE")
        self.f.ledger.accept("accept-label")


class SupplementalFindingTests(FindingScenario):
    @pytest.mark.level("integration")
    def test_low_risk_command_failure_returns_to_author_without_fabricated_finding(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.config["_defaults"]["implementer"] = "middle-implementer"
        f.g["agents"]["author"]["profile"] = "middle-implementer"
        (registered,) = f.verification_commands
        f.register_checks(
            {
                **registered,
                "execution": {
                    **registered["execution"],
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; assert Path('lib/example.dart').read_text() != 'before'; "
                        + workflow_fixture.REPORT_FULL_TEST,
                    ],
                },
            }
        )
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        red = f.verify()
        self.assertEqual("FAIL", red["outcome"])
        route = f.ledger.next_actions()["verification_repairs"]["verify-label"]
        f.ledger.correct(route["node_id"], route["request"])
        f.start("write-label")
        (f.root / "lib/example.dart").write_text("after")
        f.ledger.finish("write-label", f.report("write-label"))
        green = f.verify()
        self.assertEqual("PASS", green["outcome"])
        self.assertNotEqual(red["receipts"]["behavior"], green["receipts"]["behavior"])
        f.ledger.accept("accept-label")
        state = f.ledger.read()
        self.assertEqual("done", state["nodes"]["accept-label"]["status"])
        self.assertFalse(state.get("review_findings"))
        self.assertFalse(any(event.get("role") == "judge" for event in state["events"]))

    @pytest.mark.level("integration")
    def test_first_supplemental_failure_on_untouched_candidate_reopens_original_author(
        self,
    ) -> None:
        self._run_supplemental_check(baseline_failure=True)

    @pytest.mark.level("integration")
    def test_judge_requested_existing_check_keeps_author_and_final_receipts(self) -> None:
        self._run_supplemental_check()

    def _run_supplemental_check(
        self, *, known_defect: bool = False, baseline_failure: bool = False
    ) -> None:
        from factory.project.profile_io import load_profile

        self.f = f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.require_fixture_review()
        source = f.g["sources"]["request"]
        task = f.g["tasks"]["label"]
        for criterion in ("AC-02", "AC-03"):
            source["acceptance"].append({**source["acceptance"][0], "id": criterion})
            task["acceptance_ids"].append(criterion)
            task["required_checks"][0]["criteria"].append(criterion)
        f.fixture_policy = """id: unit-fixture
decisions:
  - id: extra-needed
    type: predicate
    min_confidence: 0.4
    question: Is this extra check mandatory at intake?
gates:
  - id: optional-quality
    at: [implement.verify]
    checks:
      - id: focused-extra
        level: slice
        decision: extra-needed
        kind: static
        method: Existing focused command
        execution:
          argv: ["{python}", "-c", "print('focused extra')"]
          cwd: .
          timeout_seconds: 10
          inputs: [extra-input.txt]
"""
        if baseline_failure:
            f.fixture_policy = f.fixture_policy.replace(
                "print('focused extra')", "raise SystemExit(1)"
            )
            f.g["agents"]["author"]["profile"] = "middle-implementer"
            f.config["_defaults"]["implementer"] = "middle-implementer"
        f.fixture_policy = f.fixture_policy.replace('"{python}"', json.dumps(sys.executable))
        (f.root / "extra-input.txt").write_text("original input")
        project = yaml.safe_load(f.fixture_policy)
        project["gates"][0]["checks"].extend(f.verification_commands)
        f.fixture_profile.write_text(yaml.safe_dump(project))
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        f.g["tasks"]["label"]["policy_decisions"] = {
            "extra-needed": {"probability": 0.1, "source": "coordinator", "reason": "Not mandatory"}
        }
        review = next(node for node in f.g["nodes"] if node["id"] == "review-label")
        review["resources"] = [*review.get("resources", []), "project-checks"]
        f.init()
        self.work()
        f.start("review-label", "reviewer-session")
        self.assertTrue(f.config["profiles"]["judge"]["capabilities"]["commands"])
        before_check = f.ledger.read()
        self.assertIn("project-checks", review["resources"])
        self.assertFalse(
            any(
                check["kind"] != "observation"
                for check in f.ledger.finish_requirements(before_check, review)["allowed_checks"]
            )
        )
        with self.assertRaisesRegex(Invalid, "Unknown assigned command"):
            f.ledger.run_check("review-label", "behavior")
        self.assertEqual(before_check, f.ledger.read())
        [receipt] = before_check["executions"]
        assessments = {
            "AC-01": {"conclusion": "Specified label verified", "receipts": [receipt]},
            "AC-02": {"conclusion": "Existing action verified", "receipts": [receipt]},
            "AC-03": {
                "conclusion": "Need focused coverage",
                "receipts": [],
                "requested_checks": ["focused-extra"],
            },
        }
        draft = f.report(
            "review-label",
            "BLOCKED",
            verdict="NEEDS_WORK" if known_defect else "RETHINK",
            findings=[self.finding] if known_defect else [],
            stage_result="CHECKS_REQUESTED",
            summary="Coordinator: request the existing optional focused-extra command on this candidate",
        )
        draft["criterion_assessments"] = assessments
        f.ledger.finish("review-label", draft)
        review_evidence = explain(f.ledger, "review-label", draft["dispatch_id"], None)
        self.assertEqual(assessments, review_evidence["report"]["report"]["criterion_assessments"])
        status = f.ledger.next_actions()
        [handoff] = status["handoffs"]["review-label"]
        self.assertEqual("engine", handoff["role"])
        self.assertEqual(assessments, handoff["criteria"])
        before = f.ledger.read()
        self.assertEqual(["revise"], status["corrections"]["review-label"])
        self.assertEqual(
            "CHECKS_REQUESTED", before["nodes"]["review-label"]["report"]["stage_result"]
        )
        self.assertIn("focused-extra", before["nodes"]["review-label"]["report"]["summary"])
        graph = deepcopy(before["graph"])
        graph["nodes"].append(
            dict(
                id="requested-behavior",
                task="label",
                stage="verify",
                agent=None,
                depends_on=["verify-label"],
                owns=[],
                resources=["project-checks"],
                required_check_ids=["focused-extra"],
            )
        )
        next(n for n in graph["nodes"] if n["id"] == "review-label")["depends_on"].append(
            "requested-behavior"
        )
        unrequested = deepcopy(graph)
        unrequested["nodes"][-1]["required_check_ids"] = ["behavior"]
        with self.assertRaisesRegex(Invalid, "must match the Judge's requested checks"):
            f.ledger.revise(unrequested, "Substituted a registered but unrequested check")
        rewritten = deepcopy(graph)
        check = rewritten["tasks"]["label"]["required_checks"][0]
        assert check["kind"] != "observation"
        check["execution"]["argv"] = ["false"]
        with self.assertRaisesRegex(Invalid, "cannot change task obligations|missing/changed"):
            f.ledger.revise(rewritten, "Changed the project command")
        self.assertEqual(before, f.ledger.read())
        changed = deepcopy(graph)
        changed["tasks"]["label"]["reason"] = "Unrelated task edit"
        with self.assertRaisesRegex(Invalid, "cannot change task obligations"):
            f.ledger.revise(changed, "Not an evidence-only request")
        self.assertEqual(before, f.ledger.read())
        (f.root / "lib/example.dart").write_text("unreviewed candidate")
        with self.assertRaisesRegex(Invalid, "Check request candidate changed"):
            f.ledger.revise(graph, "Stale candidate")
        self.assertEqual(before, f.ledger.read())
        (f.root / "lib/example.dart").write_text("before")
        f.ledger.revise(graph, "Judge requested an existing focused check; candidate unchanged")
        revised = f.ledger.read()
        for node in ["write-label", "verify-label"]:
            self.assertEqual(before["nodes"][node], revised["nodes"][node])
        self.assertEqual("pending", revised["nodes"]["review-label"]["status"])
        focused = f.verify("requested-behavior")
        if baseline_failure:
            self.assertEqual("FAIL", focused["outcome"])
            route = f.ledger.next_actions()["verification_repairs"]["requested-behavior"]
            request = route["request"]
            self.assertEqual(
                before["nodes"]["write-label"]["dispatch_id"], request["author_dispatch_id"]
            )
            decision = f.ledger.correct("write-label", request)
            self.assertEqual(decision, f.ledger.correct("write-label", request))
            self.assertEqual(list(focused["receipts"].values()), decision["check_receipts"])
            self.assertEqual(
                (True, 0, "retry", "middle-implementer"),
                (
                    decision.get("baseline_repair"),
                    decision["failure_count"],
                    decision["decision"],
                    decision["to_profile"],
                ),
            )
            self.assertEqual(before["counters"], f.ledger.read()["counters"])
            self.assertIn("write-label", f.ledger.next_actions()["runnable"])
            return
        self.assertEqual("PASS", focused["outcome"])
        old_dispatch = draft["dispatch_id"]
        if known_defect:
            finding = f.ledger.read()["review_findings"]["label"]["REV-1"]
            self.assertEqual("review-label", finding["history"][0]["node_id"])
            f.start("review-label", "reviewer-session")
            self.assertNotEqual(
                old_dispatch, f.ledger.read()["nodes"]["review-label"]["dispatch_id"]
            )
            with self.assertRaisesRegex(Invalid, "Stale report identity"):
                f.ledger.finish("review-label", draft)
            self.assertEqual("running", f.ledger.read()["nodes"]["review-label"]["status"])
            self.assertEqual("open", finding["status"])
            self.assertEqual(1, f.ledger.read()["nodes"]["write-label"]["attempt"])
            with self.assertRaisesRegex(Invalid, "Unresolved or omitted blocking"):
                f.ledger.finish(
                    "review-label", f.report("review-label", "PASS", verdict="APPROVE", findings=[])
                )
            f.ledger.finish(
                "review-label",
                f.report("review-label", "FAIL", verdict="NEEDS_WORK", findings=[self.finding]),
            )
            self.retry_work()
            self.assertEqual("PASS", f.verify("requested-behavior")["outcome"])
            self.review(
                [dict(id="REV-1", status="fixed", evidence="Fresh checks and repaired assertion")],
                "PASS",
                "APPROVE",
            )
            f.ledger.accept("accept-label")
            history = f.ledger.read()["review_findings"]["label"]["REV-1"]["history"]
            self.assertEqual(["open", "open", "ready", "fixed"], [e["status"] for e in history])
            return
        f.start("review-label", "reviewer-session")
        final_assessments = deepcopy(assessments)
        final_assessments["AC-03"] = {
            "conclusion": "Focused verification passed",
            "receipts": [focused["receipts"]["focused-extra"]],
        }
        f.ledger.finish(
            "review-label",
            f.report(
                "review-label",
                verdict="APPROVE",
                findings=[],
                criterion_assessments=final_assessments,
            ),
        )
        (f.root / "extra-input.txt").write_text("changed after focused receipt")
        with self.assertRaisesRegex(
            Invalid, "stale engine verification|Runner evidence invalidated by later write"
        ):
            f.ledger.accept("accept-label")
        (f.root / "extra-input.txt").write_text("original input")
        f.ledger.accept("accept-label")
        final = f.ledger.read()
        self.assertEqual({}, final["counters"])
        self.assertEqual(1, final["nodes"]["write-label"]["attempt"])
        self.assertEqual(1, final["nodes"]["verify-label"]["attempt"])
        self.assertEqual(1, final["nodes"]["requested-behavior"]["attempt"])
        self.assertEqual(2, final["nodes"]["review-label"]["attempt"])
        self.assertCountEqual(
            ["behavior", "focused-extra"],
            [execution["spec"]["id"] for execution in final["executions"].values()],
        )

    @pytest.mark.level("integration")
    def test_known_defect_records_judge_finding_before_requested_verification(self) -> None:
        self._run_supplemental_check(known_defect=True)


class IntegrationFindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.batch()
        f.g["agents"]["reviewer"] = dict(role="judge", profile="judge")
        for tid in ["label", "second", "integrated"]:
            f.g["tasks"][tid].update(independent_review=True, risk="moderate")
        f.g["nodes"].append(
            dict(
                id="review-label",
                task="label",
                stage="review",
                agent="reviewer",
                depends_on=["verify-label"],
                owns=[],
                resources=["project-checks"],
            )
        )
        f.g["nodes"][2]["depends_on"] = ["review-label"]
        f.g["nodes"].append(
            dict(
                id="review-second",
                task="second",
                stage="review",
                agent="reviewer",
                depends_on=["verify-second"],
                owns=[],
                resources=["project-checks"],
            )
        )
        next(n for n in f.g["nodes"] if n["id"] == "accept-second")["depends_on"] = [
            "review-second"
        ]
        next(n for n in f.g["nodes"] if n["id"] == "review-all")["agent"] = "reviewer"

    def first(self, findings: list[dict[str, Any]] | None = None, ready: bool = False) -> None:
        f = self.f
        f.start("write-label", self.author_handle())
        updates = (
            [dict(id="REV-1", status="ready", evidence="Author corrected original defect")]
            if ready
            else []
        )
        f.ledger.finish("write-label", f.report("write-label", finding_updates=updates))
        self.assertEqual("PASS", f.verify("verify-label")["outcome"])
        self.review("review-label", findings or [])
        f.ledger.accept("accept-label")

    def author_handle(self) -> str:
        f = self.f
        state = f.ledger.read()
        node = next(n for n in state["graph"]["nodes"] if n["id"] == "write-label")
        key = agent_key(node)
        session = state["sessions"].get(key)
        return session["handle"] if session else key + "-session"

    def second(
        self,
        content: str = "Final authorized outcome",
        *,
        findings: list[dict[str, Any]] | None = None,
    ) -> None:
        f = self.f
        f.start("write-second", self.author_handle())
        (f.root / "lib/example.dart").write_text(content)
        f.ledger.finish("write-second", f.report("write-second"))
        self.assertEqual("PASS", f.verify("verify-second")["outcome"])
        self.review("review-second", findings or [])
        f.ledger.accept("accept-second")

    def verify_all(self, outcome: str = "PASS") -> None:
        self.assertEqual(outcome, self.f.verify("verify-all")["outcome"])

    def review(self, node: str, findings: list[dict[str, Any]], outcome: str = "PASS") -> None:
        f = self.f
        f.start(node, "independent-reviewer")
        f.ledger.finish(
            node,
            f.report(
                node,
                outcome,
                findings=findings,
                verdict="APPROVE" if outcome == "PASS" else "NEEDS_WORK",
            ),
        )

    def finding(self, task: str = "label", owner: str = "write-label") -> dict[str, Any]:
        role = self.f.g["agents"]["author"]["role"]
        return dict(
            task_id=task,
            id="REV-1",
            status="open",
            blocking=True,
            owner_role=role,
            owner_node_id=owner,
            summary="Integration regression",
            evidence="Current failing scenario",
        )

    def _shared_regression(self, *, drift: bool) -> tuple[dict[str, Any], str]:
        f = self.f
        path = "lib/example.dart"
        self.enterContext(patch.dict(os.environ, {"TZ": "UTC"}))
        f.g["agents"]["author"]["profile"] = "middle-implementer"
        f.config["_defaults"]["implementer"] = "middle-implementer"
        f.g["agents"]["other"] = dict(role="implementer", profile="middle-implementer")
        writer = next(n for n in f.g["nodes"] if n["id"] == "write-second")
        writer["agent"] = "other"
        dependency = "lib/dependency.txt"
        writer["owns"].append(dependency)
        for key in ("second", "integrated"):
            f.g["tasks"][key]["scope"].append(dependency)
        (f.root / dependency).write_text("initial")
        (check,) = f.verification_commands
        f.register_checks(
            {
                **check,
                "kind": "static",
                "execution": {
                    **check["execution"],
                    "inputs": [dependency],
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; assert Path('lib/example.dart').read_text() == 'before'",
                    ],
                },
            }
        )
        f.init()
        self.first()
        f.start("write-second")
        (f.root / path).write_text("changed downstream")
        (f.root / dependency).write_text("changed too")
        f.ledger.finish(
            "write-second", f.report("write-second", "BLOCKED", stage_result="SOURCE_DRIFT")
        )
        prior = f.ledger.read()
        source = prior["nodes"]["write-second"]["dispatch_id"]
        if drift:
            os.environ["TZ"] = "Pacific/Honolulu"
        f.ledger.reintake(deepcopy(prior["graph"]), "Refresh shared scope", "Owner approved")
        f.start("write-label", self.author_handle())
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("FAIL", f.verify()["outcome"])
        return f.ledger.next_actions()["verification_repairs"]["verify-label"]["request"], source

    @pytest.mark.level("integration")
    def test_changed_environment_prevents_inherited_write_exemption(self) -> None:
        request, _ = self._shared_regression(drift=True)
        decision = self.f.ledger.correct("write-label", request)
        self.assertNotIn("inherited_writes", decision)
        self.assertEqual(1, decision["failure_count"])

    @pytest.mark.level("integration")
    def test_reaccepted_foreign_write_costs_repair_without_rejecting_the_profile(self) -> None:
        f = self.f
        path = "lib/example.dart"
        request, source = self._shared_regression(drift=False)
        decision = f.ledger.correct("write-label", request)
        self.assertEqual(("retry", 0), (decision["decision"], decision["failure_count"]))
        self.assertEqual({path: source, "lib/dependency.txt": source}, decision["inherited_writes"])
        self.assertEqual(decision, f.ledger.correct("write-label", request))
        f.start("write-label", self.author_handle())
        self.assertEqual(1, RepairBudget(f.ledger.read(), "label").used)
        (f.root / path).write_text("new local defect")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("FAIL", f.verify()["outcome"])
        repair = f.ledger.next_actions()["verification_repairs"]["verify-label"]["request"]
        rejected = f.ledger.correct("write-label", repair)
        self.assertEqual(("escalate", 1), (rejected["decision"], rejected["failure_count"]))

    @pytest.mark.level("integration")
    def test_engine_runs_final_gates_before_independent_judge_reviews(self) -> None:
        f = self.f
        task = f.g["tasks"]["integrated"]
        kinds: tuple[Literal["static", "build"], ...] = ("static", "build")
        profile: ProjectData = {
            "id": "unit-fixture",
            "gates": [
                {
                    "id": "integration-gates",
                    "at": ["implement.verify"],
                    "checks": [
                        {
                            "id": "final-" + kind,
                            "kind": kind,
                            "level": "final",
                            "method": f"Run the final {kind} check",
                            "execution": deepcopy(task["required_checks"][0]["execution"]),
                        }
                        for kind in kinds
                    ],
                }
            ],
        }
        profile["gates"][0]["checks"].extend(f.verification_commands)
        f.fixture_profile.write_text(yaml.safe_dump(profile))
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        task["required_checks"].extend(
            check
            for check in required_checks(f.config["_project"]["data"], task, final=True)
            if check["id"] != "behavior"
        )
        f.init()
        self.first()
        self.second()
        verified = f.verify("verify-all")
        self.assertEqual("PASS", verified["outcome"])
        self.review("review-all", [])
        f.ledger.accept("accept-all")
        f.ledger.archive(
            "completed", "Engine ran tests, static analysis and build. Judge reviewed the results."
        )
        state = f.ledger.read()
        self.assertEqual(
            {"tests", "static", "build"},
            {state["executions"][key]["spec"]["kind"] for key in verified["receipts"].values()},
        )
        self.assertNotIn("handle", state["nodes"]["verify-all"])
        self.assertNotEqual(
            state["nodes"]["write-label"]["handle"], state["nodes"]["review-all"]["handle"]
        )

    @pytest.mark.level("integration")
    def test_final_review_refreshes_prior_closure_after_later_shared_file_write(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify("verify-label")["outcome"])
        self.review("review-label", [self.finding()], "FAIL")
        f.ledger.retry("write-label", "review", "Fix original finding", "All workers terminal")
        self.first([dict(id="REV-1", status="fixed", evidence="Slice recheck")], ready=True)
        prior = f.ledger.read()["review_findings"]["label"]["REV-1"]["reviewed"]
        self.second()
        self.verify_all()
        state = f.ledger.read()
        with self.assertRaisesRegex(ValueError, "Stale"):
            review_findings.gate(
                state,
                "label",
                snapshot(f.root, state["graph"]["tasks"]["label"]["scope"]),
                state["graph"]["sources"]["request"]["hash"],
            )
        f.claim("review-all")
        packet = f.ledger.packet("review-all")
        self.assertEqual("label", packet["review_findings"]["label:REV-1"]["task_id"])
        self.assertEqual("REV-1", packet["review_findings"]["label:REV-1"]["id"])
        self.assertNotIn("history", packet["review_findings"]["label:REV-1"])
        self.assertEqual("label", packet["integration_owners"]["write-label"]["task_id"])
        self.assertEqual("implementer", packet["integration_owners"]["write-label"]["role"])
        self.assertEqual(["lib/example.dart"], packet["integration_owners"]["write-label"]["owns"])
        self.assertEqual({"label", "second"}, set(packet["integration_tasks"]))
        f.ledger.bind("review-all", "independent-reviewer", "gpt-6.1-sol")
        with self.assertRaisesRegex(Invalid, "omitted"):
            f.ledger.finish("review-all", f.report("review-all", verdict="APPROVE", findings=[]))
        f.ledger.finish(
            "review-all",
            f.report(
                "review-all",
                verdict="APPROVE",
                findings=[
                    dict(
                        task_id="label",
                        id="REV-1",
                        status="fixed",
                        evidence="Independent final byte recheck",
                    )
                ],
            ),
        )
        f.ledger.accept("accept-all")
        f.ledger.archive("completed", "Integration rechecked original finding")
        item = f.ledger.read()["review_findings"]["label"]["REV-1"]
        self.assertEqual(prior, item["history"][-2])
        self.assertNotEqual(prior["files"], item["reviewed"]["files"])
        self.assertEqual("integrated", item["reviewed"]["review_task_id"])
        (f.root / "lib/example.dart").write_text("Later regression")
        with self.assertRaisesRegex(ValueError, "Stale"):
            review_findings.gate(
                f.ledger.read(),
                "label",
                snapshot(f.root, state["graph"]["tasks"]["label"]["scope"]),
                state["graph"]["sources"]["request"]["hash"],
            )

    @pytest.mark.level("integration")
    def test_integration_findings_are_task_qualified_and_owner_is_explicit(self) -> None:
        f = self.f
        f.init()
        self.first()
        self.second()
        self.verify_all()
        f.claim("review-all")
        f.ledger.bind("review-all", "independent-reviewer", "gpt-6.1-sol")
        bad = self.finding()
        bad.pop("owner_node_id")
        with self.assertRaisesRegex(Invalid, "requires owner_node_id"):
            f.ledger.finish(
                "review-all", f.report("review-all", "FAIL", verdict="NEEDS_WORK", findings=[bad])
            )
        bad = self.finding(owner="write-second")
        with self.assertRaisesRegex(Invalid, "owner_node_id"):
            f.ledger.finish(
                "review-all", f.report("review-all", "FAIL", verdict="NEEDS_WORK", findings=[bad])
            )
        findings = [self.finding(), self.finding("second", "write-second")]
        f.ledger.finish(
            "review-all", f.report("review-all", "FAIL", verdict="NEEDS_WORK", findings=findings)
        )
        state = f.ledger.read()
        self.assertEqual(
            {"label:REV-1", "second:REV-1"}, set(review_findings.view(state, "integrated"))
        )
        self.assertEqual("open", state["review_findings"]["label"]["REV-1"]["status"])
        self.assertEqual("open", state["review_findings"]["second"]["REV-1"]["status"])

    @pytest.mark.level("integration")
    def test_failed_integration_verification_routes_to_predecessor_then_rechecks(self) -> None:
        f = self.f
        f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer")
        f.config["_defaults"]["implementer"] = "middle-implementer"
        f.config["profiles"]["middle-implementer"]["escalation"] = {
            "to": "senior-implementer",
            "after_failed_attempts": 2,
        }
        f.init()
        self.first()
        self.second()
        self.verify_all()
        self.review("review-all", [self.finding()], "FAIL")
        state = f.ledger.read()
        request = dict(
            author_dispatch_id=state["nodes"]["write-label"]["dispatch_id"],
            evidence_node="review-all",
            evidence_dispatch_id=state["nodes"]["review-all"]["dispatch_id"],
            cause="review",
            kind="quality",
            reason="Judge reproduced predecessor defect",
            terminal_evidence="All tasks terminal",
            handoff="label:REV-1 remains open",
        )
        self.assertEqual("retry", f.ledger.correct("write-label", request)["decision"])
        state = f.ledger.read()
        self.assertEqual(0, RepairBudget(state, "label").used)
        self.assertTrue(all(v["status"] == "pending" for v in state["nodes"].values()))
        self.first([dict(id="REV-1", status="fixed", evidence="Slice recheck")], ready=True)
        self.assertEqual(1, RepairBudget(f.ledger.read(), "label").used)
        # A real project fixture is repaired; the declared gate remains unchanged.
        # The initial command uses a project input that the author may repair.
        self.second("Final corrected shared result")
        self.verify_all()
        self.review(
            "review-all",
            [dict(task_id="label", id="REV-1", status="fixed", evidence="Final regression gone")],
        )
        f.ledger.accept("accept-all")
        f.ledger.archive("completed", "Corrected integration finding")
        self.assertEqual(
            ["open", "ready", "fixed", "fixed"],
            [e["status"] for e in f.ledger.read()["review_findings"]["label"]["REV-1"]["history"]],
        )

    @pytest.mark.level("integration")
    def test_cross_source_integration_correction_checks_exact_owner_and_fresh_bytes(self) -> None:
        f = self.f
        f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer")
        f.config["_defaults"]["implementer"] = "middle-implementer"
        f.config["profiles"]["middle-implementer"]["escalation"] = {
            "to": "senior-implementer",
            "after_failed_attempts": 2,
        }
        f.g["sources"]["other"] = deepcopy(f.g["sources"]["request"])
        f.g["sources"]["other"]["text"] = "Independent integration source"
        task = f.g["tasks"]["integrated"]
        task["source"] = "other"
        task["acceptance_ids"].append("request:AC-01")
        task["required_checks"][0]["criteria"].append("request:AC-01")
        f.init()
        self.first()
        self.second(
            findings=[{**self.finding("second", "write-second"), "blocking": False}],
        )
        self.verify_all()
        self.review("review-all", [self.finding()], "FAIL")
        state = f.ledger.read()
        request = dict(
            author_dispatch_id=state["nodes"]["write-second"]["dispatch_id"],
            evidence_node="review-all",
            evidence_dispatch_id=state["nodes"]["review-all"]["dispatch_id"],
            cause="tests",
            kind="quality",
            reason="Integration failure",
            terminal_evidence="All terminal",
            handoff="Correct task-qualified finding",
        )
        with self.assertRaisesRegex(Invalid, "assigned to this author"):
            f.ledger.correct("write-second", request)
        self.assertEqual(state, f.ledger.read())
        request["author_dispatch_id"] = state["nodes"]["write-label"]["dispatch_id"]
        original = (f.root / "lib/example.dart").read_text()
        (f.root / "lib/example.dart").write_text("Changed after integration failure")
        with self.assertRaisesRegex(Invalid, "evidence is stale"):
            f.ledger.correct("write-label", request)
        self.assertEqual(state, f.ledger.read())
        (f.root / "lib/example.dart").write_text(original)
        self.assertEqual("retry", f.ledger.correct("write-label", request)["decision"])
        item = f.ledger.read()["review_findings"]["label"]["REV-1"]
        self.assertEqual(
            state["graph"]["sources"]["request"]["hash"], item["reviewed"]["source_hash"]
        )
        self.assertNotEqual(
            state["graph"]["sources"]["other"]["hash"], item["reviewed"]["source_hash"]
        )

        f.start("write-label", self.author_handle())
        failure = f.report("write-label", "FAIL", stage_result="FAIL_CODE")
        f.ledger.finish("write-label", failure)
        request.update(
            author_dispatch_id=failure["dispatch_id"],
            evidence_node="write-label",
            evidence_dispatch_id=failure["dispatch_id"],
            reason="The first corrective attempt failed",
        )
        self.assertEqual("escalate", f.ledger.correct("write-label", request)["decision"])
        f.start("write-label", "senior-session")
        after_escalation = f.ledger.read()
        self.assertEqual("senior-implementer", after_escalation["nodes"]["write-label"]["profile"])
        report = f.report("write-label")
        with self.assertRaisesRegex(Invalid, r"label:REV-1.*finding_updates.*ready"):
            f.ledger.finish("write-label", report)
        self.assertEqual(after_escalation, f.ledger.read())
        report["finding_updates"] = [
            dict(id="REV-1", status="ready", evidence="Corrected integration defect")
        ]
        f.ledger.finish("write-label", report)
        registry = f.ledger.read()["review_findings"]
        self.assertEqual("ready", registry["label"]["REV-1"]["status"])
        self.assertEqual(after_escalation["review_findings"]["second"], registry["second"])

    @pytest.mark.level("integration")
    def test_engine_verification_cannot_claim_a_writer_session_or_finish_a_report(self) -> None:
        f = self.f
        f.init()
        self.first()
        self.second()
        with self.assertRaisesRegex(Invalid, "Use workflow verify"):
            f.claim("verify-all")
        with self.assertRaisesRegex(Invalid, "Bind only a reserved dispatch"):
            f.ledger.bind("verify-all", self.author_handle(), "gpt-6.1-sol")
        self.verify_all()
        self.assertNotIn("handle", f.ledger.read()["nodes"]["verify-all"])


if __name__ == "__main__":
    unittest.main()
