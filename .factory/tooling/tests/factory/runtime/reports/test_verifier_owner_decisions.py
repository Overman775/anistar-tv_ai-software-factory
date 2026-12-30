"""Owner evidence across revisions of a single final acceptance assignment."""

import unittest
from copy import deepcopy

import pytest

from factory.runtime import final_review, verifier, workflow_query
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class VerifierOwnerDecisionTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_verifier_submission_rejects_invalid_assessments_before_persisting(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        node = "verifier-label"
        f.start(node)
        requirements = f.ledger.packet(node)["verifier_requirements"]
        assessments = {
            key: {
                "source": item["source"],
                "status": "confirmed",
                "observation": "Observed on the current candidate.",
                "evidence": ["fixture:observation"],
            }
            for key, item in requirements.items()
        }
        draft = f.report(node, verifier_assessments=assessments)
        del draft["files"]
        state = f.ledger.read()
        task = state["graph"]["tasks"]["label"]
        criteria = set(task["acceptance_ids"]) | {
            "local:" + item["id"] for item in task.get("local_acceptance_criteria", [])
        }
        invalid_legacy = {
            **draft,
            "criterion_assessments": {
                key: {"conclusion": "Observed.", "receipts": [], "requested_checks": []}
                for key in criteria
            },
        }
        with self.assertRaisesRegex(
            ValueError, "assessment needs a receipt, assigned observation or specific check"
        ):
            f.ledger.prepare_report(node, invalid_legacy, [], submit=True)
        invalid_verifier = deepcopy(draft)
        invalid_verifier["verifier_assessments"]["task-goal"]["evidence"] = []
        with self.assertRaisesRegex(ValueError, "needs primary evidence"):
            f.ledger.prepare_report(node, invalid_verifier, [], submit=True)
        after = f.ledger.read()
        self.assertNotIn("submission", after["nodes"][node])
        self.assertFalse(
            any(
                event["event"] == "report_submitted" and event.get("node") == node
                for event in after["events"]
            )
        )
        accepted = f.ledger.prepare_report(node, draft, [], submit=True)
        self.assertIn("submission", f.ledger.read()["nodes"][node])
        candidate = f.root / "lib/example.dart"
        previous = candidate.read_text(encoding="utf-8")
        candidate.write_text("changed after submission", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Stale/incomplete file evidence"):
            f.ledger.finish(node, accepted)
        candidate.write_text(previous, encoding="utf-8")
        f.ledger.finish(node, accepted)
        self.assertEqual("done", f.ledger.read()["nodes"][node]["status"])

    @pytest.mark.level("unit")
    def test_dod_table_and_heading_only_clauses_keep_separate_source_lines(self) -> None:
        text = "# Ready\n\n| Condition | Evidence |\n| --- | --- |\n| Ship docs | Link |\n| Show workflow | Video |\n"
        self.assertEqual(
            verifier.dod_clauses(text), {5: "| Ship docs | Link |", 6: "| Show workflow | Video |"}
        )
        self.assertEqual(
            verifier.dod_clauses("# Ready\n\n## Ship docs\n## Show workflow\n"),
            {3: "Ship docs", 4: "Show workflow"},
        )

    @pytest.mark.level("integration")
    def test_reintake_replaces_a_verifier_question_about_obsolete_obligations(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        node = "verifier-label"
        f.start(node)
        requirements = f.ledger.packet(node)["verifier_requirements"]
        assessments = {
            key: {
                "source": item["source"],
                "status": "missing",
                "observation": "Needs evidence",
                "evidence": [],
            }
            for key, item in requirements.items()
        }
        f.ledger.finish(
            node,
            f.report(
                node, "BLOCKED", stage_result="EVIDENCE_MISSING", verifier_assessments=assessments
            ),
        )
        before = f.ledger.read()
        dispatch = before["nodes"][node]["dispatch_id"]
        revised = deepcopy(before["graph"])
        revised["tasks"]["label"]["outcome"] = "Review the revised user-visible label."
        f.ledger.reintake(revised, "Owner changed the result", "owner:revision")
        self.assertEqual(f.ledger.read()["nodes"][node]["status"], "pending")
        self.assertEqual(
            workflow_query.explain(f.ledger, node, dispatch, None)["report"]["report"]["outcome"],
            "BLOCKED",
        )

    @pytest.mark.level("integration")
    def test_explicit_review_route_requires_a_verifier_profile(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.config["_defaults"].pop("verifier", None)
        f.config["implement"] = {"review_launch": "manual"}
        with self.assertRaisesRegex(ValueError, "requires a Verifier profile"):
            final_review.settings(f.root, f.config)

    @pytest.mark.level("integration")
    def test_a_dod_waiver_is_scoped_to_its_original_clause(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        (f.root / "ready.md").write_text(
            "# Ready\n\n- Update support notes.\n- Record a screen walkthrough.\n", encoding="utf-8"
        )
        f.fixture_policy = "id: unit-fixture\ndocuments:\n  ready:\n    path: ready.md\n    category: definition-of-done\n"
        f.register_checks(*f.verification_commands)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        node = "verifier-label"
        f.start(node)
        requirements = f.ledger.packet(node)["verifier_requirements"]
        keys = [key for key in requirements if key.startswith("dod:")]
        self.assertEqual(keys, ["dod:ready:L3", "dod:ready:L4"])
        rows = {
            key: {
                "source": value["source"],
                "status": "confirmed",
                "observation": "Observed.",
                "evidence": ["fixture:confirmed"],
            }
            for key, value in requirements.items()
        }
        for key in keys:
            rows[key].update(
                status="missing", observation=requirements[key]["requirement"], evidence=[]
            )
        f.ledger.finish(
            node,
            f.report(node, "BLOCKED", stage_result="EVIDENCE_MISSING", verifier_assessments=rows),
        )
        first, second = keys
        f.ledger.record_verifier_owner(
            node,
            {
                first: {
                    "status": "waived",
                    "question": rows[first]["observation"],
                    "response": "Waive support notes for this task.",
                    "reference": "owner:waiver",
                }
            },
        )
        f.start(node)
        rows[first].update(status="waived", evidence=["owner:waiver"])
        with self.assertRaisesRegex(ValueError, "outcome must follow its criterion assessments"):
            f.ledger.finish(node, f.report(node, verifier_assessments=rows))
        rows[second].update(status="confirmed", evidence=["fixture:walkthrough"])
        f.ledger.finish(node, f.report(node, verifier_assessments=rows))
        f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_final_requirements_keep_distinct_sources_and_local_criteria(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        state = f.init()
        graph = state["graph"]
        task = graph["tasks"]["label"]
        node = next(item for item in graph["nodes"] if item["id"] == "verifier-label")
        task["kind"] = "integration"
        task["acceptance_ids"].append("audit:AC-01")
        graph["sources"]["audit"] = deepcopy(graph["sources"][task["source"]])
        external = graph["sources"]["audit"]["acceptance"][0]
        external["requirement"] = "Check the separate order history."
        task["local_acceptance_criteria"] = [
            {**external, "requirement": "Check the local display."}
        ]
        expected = {"AC-01", "audit:AC-01", "local:AC-01"}
        request = final_review.request(state, node)
        self.assertEqual({item["id"] for item in request["context"]["requirements"]}, expected)
        self.assertEqual(
            {item["id"] for item in request["context"]["sources"]}, {task["source"], "audit"}
        )
        self.assertEqual(set(verifier.verifier_requirements(state, node)), expected | {"task-goal"})

    @pytest.mark.level("integration")
    def test_revised_candidate_requires_current_observation_and_explicit_risk_reuse(self) -> None:
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        fixture.enable_verifier()
        fixture.config["implement"] = {"review_launch": "disabled"}
        fixture.init()
        ledger = fixture.ledger
        node = "verifier-label"
        author = "write-label"
        candidate = fixture.root / "lib/example.dart"

        fixture.start(author)
        candidate.write_text("first candidate", encoding="utf-8")
        ledger.finish(author, fixture.report(author))
        self.assertEqual("PASS", fixture.verify()["outcome"])
        fixture.start(node)
        requirements = ledger.packet(node)["verifier_requirements"]
        risk, observation = "task-goal", "AC-01"
        questions = {
            risk: "Can the owner observe saved preference with the studio setup?",
            observation: "Does the current label match the approved screen?",
        }
        missing = {
            key: {
                "source": requirements[key]["source"],
                "status": "missing",
                "observation": question,
                "evidence": [],
            }
            for key, question in questions.items()
        }
        ledger.finish(
            node,
            fixture.report(
                node, "BLOCKED", stage_result="EVIDENCE_MISSING", verifier_assessments=missing
            ),
        )
        first_decisions = ledger.record_verifier_owner(
            node,
            {
                risk: {
                    "status": "risk_accepted",
                    "question": questions[risk],
                    "response": "Accept the unknown studio check for this task.",
                    "reference": "owner:17",
                },
                observation: {
                    "status": "owner_observed",
                    "question": questions[observation],
                    "response": "The visible label matches on this build.",
                    "reference": "owner:18",
                },
            },
        )
        first_dispatch = first_decisions[risk]["dispatch_id"]
        history = workflow_query.explain(ledger, node, first_dispatch, None)
        self.assertEqual(history["report"]["report"]["verifier_assessments"], missing)
        self.assertFalse(history["current"])
        self.assertEqual(
            next(
                event for event in history["events"] if event["event"] == "verifier_owner_recorded"
            )["verifier_owner"],
            first_decisions,
        )
        fixture.start(node)
        self.assertEqual(ledger.packet(node)["verifier_owner"], first_decisions)
        accepted_risk = {
            **missing[risk],
            "status": "risk_accepted",
            "observation": "Owner accepted the risk of the open studio observation.",
            "evidence": ["owner:17"],
        }
        defect = {
            **missing[observation],
            "status": "defect",
            "observation": "On a second screen the current label was stale.",
            "evidence": ["lib/example.dart:1"],
        }
        ledger.finish(
            node,
            fixture.report(
                node,
                "FAIL",
                stage_result="FAIL_CODE",
                verifier_assessments={risk: accepted_risk, observation: defect},
            ),
        )
        attempts = ledger.read()["nodes"]
        ledger.retry(
            author,
            "review",
            "Fix the label",
            "Verifier is stopped",
            expected_dispatch=attempts[author]["dispatch_id"],
            evidence_dispatch=attempts[node]["dispatch_id"],
        )
        fixture.start(author)
        candidate.write_text("second candidate with repaired label", encoding="utf-8")
        ledger.finish(author, fixture.report(author))
        self.assertEqual("PASS", fixture.verify()["outcome"])
        fixture.start(node)
        packet = ledger.packet(node)
        self.assertNotIn("verifier_owner", packet)
        self.assertEqual(packet["verifier_prior_owner"], {risk: first_decisions[risk]})

        prior_observation = {
            **missing[observation],
            "status": "owner_observed",
            "evidence": ["owner:18"],
        }
        reuse = {
            **accepted_risk,
            "owner_decision_reuse": "This label-only change preserves the preference path and setup.",
        }
        for assessments in (
            {risk: accepted_risk, observation: defect},
            {risk: reuse, observation: prior_observation},
        ):
            with self.assertRaisesRegex(ValueError, "requires the recorded owner decision"):
                ledger.finish(node, fixture.report(node, verifier_assessments=assessments))

        current_observation = {
            **missing[observation],
            "status": "confirmed",
            "observation": "Both current consumers show the approved label.",
            "evidence": ["lib/example.dart:1"],
        }
        ledger.finish(
            node,
            fixture.report(
                node, verifier_assessments={risk: reuse, observation: current_observation}
            ),
        )
        ledger.accept("accept-label")
