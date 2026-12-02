"""Review packets preserve the evidence question and its session boundary."""

import json
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase

from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.project.profile_io import fingerprint
from factory.review import command_execution, decisions, reviewer_jobs
from factory.review.protocol.shapes import RequirementEvidence
from tests.factory.review.fixture_protocol import ProtocolFixture
from tests.factory.review.test_cycle_checks import fixture as check_fixture
from tests.factory.review.test_cycle_decisions import impact, review_run, submit, verification

RETENTION_RULE = "Delete only expired records without a legal hold."
RETENTION_REQUIREMENT: RequirementEvidence = {"kind": "requirement", "requirement_id": "R-04"}
NIGHTLY_TEST = {"kind": "tool", "tool_id": "tests", "command_index": 0}
RETENTION_TEST = "expiry and hold combinations"
RETENTION_SUBJECT: reviewer_jobs.TestSubject = {
    "check_id": "tests",
    "stage_id": "tests",
    "test": RETENTION_TEST,
}


class ReviewerJobTests(TestCase):
    def scenario(
        self,
        *,
        dependent_expectations: bool = False,
        observed_test: str | None = RETENTION_TEST,
        completed: int = 4,
    ) -> tuple[ProtocolFixture, ProcessRun]:
        root = Path(self.enterContext(TemporaryDirectory()))
        fixture = ProtocolFixture(root, mode="branch", path="worker/retention.go")

        def git(*args: str) -> bytes:
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.hooksPath=.git/unused-hooks",
                    *args,
                ],
                cwd=root,
            )

        candidate = root / fixture.path
        candidate.parent.mkdir()
        git("init", "-q")
        candidate.write_text("return expired && !legalHold\n", encoding="utf-8")
        git("add", "--", fixture.path)
        git("commit", "-qm", "Approved retention rule")
        base = git("rev-parse", "HEAD").decode().strip()
        candidate.write_text("return expired || !legalHold\n", encoding="utf-8")
        git("commit", "-qam", "Candidate retention rule")
        head = git("rev-parse", "HEAD").decode().strip()
        diff = git("diff", "--no-ext-diff", "--no-color", f"{base}...{head}")
        Path(fixture.manifest["diff_file"]).write_bytes(diff)
        policy = fixture.manifest["project_policy"]
        policy["source"] = f"git:{base}"
        policy["sha256"] = fingerprint(
            {key: value for key, value in policy.items() if key != "sha256"}
        )
        fixture.manifest.update(base_sha=base, head_sha=head, diff_sha256=sha256(diff).hexdigest())
        fixture.manifest["context"]["requirements"] = [
            {"id": "R-04", "source_id": "task", "text": RETENTION_RULE}
        ]
        nightly = next(
            check for check in fixture.manifest["additional_checks"] if check["id"] == "tests"
        )
        expected = "select()" if dependent_expectations else "[2]"
        origin = "candidate-derived" if dependent_expectations else "R-04"
        selection: dict[str, Any] = {"mode": "full", "selected": completed, "completed": completed}
        if observed_test is not None and completed:
            selection["tests"] = [observed_test]
        nightly["execution"]["argv"] = [
            sys.executable,
            "-B",
            "-c",
            "def select():\n"
            "    return [i for i, (expired, hold) in enumerate("
            "[(False, False), (False, True), (True, False), (True, True)]) "
            "if expired or not hold]\n"
            "print('selected:', select())\n"
            f"print('expected ({origin}):', {expected})\n"
            f"print({('FACTORY_TEST_SELECTION ' + json.dumps(selection))!r})",
        ]
        fixture.rebind()
        return fixture, review_run(fixture)

    @staticmethod
    def new_attempt(
        run: ProcessRun, node: str, handle: str | None = None, *, done: bool = False
    ) -> Attempt:
        attempt = Attempt(
            role="reviewer",
            node=node,
            dispatch=f"ticket-{node}",
            number=1,
            status="done" if done else "reserved",
            handle=handle,
        )
        run.state.attempts.setdefault(node, []).append(attempt)
        return attempt

    @staticmethod
    def question(method: decisions.Method) -> reviewer_jobs.EvidenceQuestion:
        return {
            "id": "retention-ids",
            "criterion_id": "R-04",
            "question": "Which IDs should be selected in the four expiry/hold cases?",
            "expected_evidence": "Compare candidate dry-run IDs with R-04 for all four cases.",
            "method": method,
            "evidence": [RETENTION_REQUIREMENT],
            "critical": True,
        }

    @staticmethod
    def run_check(fixture: ProtocolFixture, tool_id: str) -> dict[str, Any]:
        manifest = fixture.manifest
        request = f"retention-{tool_id}"
        with command_execution.project_checks(fixture.root, manifest, tool_id, request) as marker:
            return command_execution.run_check(
                fixture.root, manifest, tool_id, request, marker=marker
            )

    def successful_receipts(self, fixture: ProtocolFixture, run: ProcessRun) -> None:
        receipts = {
            check["id"]: [self.run_check(fixture, check["id"])]
            for check in fixture.manifest["checks"]
        }
        for (receipt,) in receipts.values():
            self.assertEqual("PASS", receipt["status"], receipt["stages"])
        run.state.facts["checks"] = receipts

    def test_b26_critical_direct_compares_dry_run_with_approved_table(self) -> None:
        fixture, run = self.scenario()
        route = submit(
            run,
            impact("critical", "Wrong selection deletes the only record copies permanently."),
            verification(
                "direct", "Compare actual dry-run IDs for four cases with the approved R-04 table."
            ),
        )
        self.assertEqual("high", route["depth"])
        self.successful_receipts(fixture, run)
        main = self.new_attempt(run, reviewer_jobs.MAIN, "session-main", done=True)
        packet = reviewer_jobs.main_packet(run, fixture.manifest, main)
        self.assertCountEqual(
            ["system-design", "runtime-safety", "verification-quality"], packet["directions"]
        )
        self.assertIn("SYS-INTENT", packet["directions"]["verification-quality"])
        self.assertEqual("R-04", packet["context"]["requirements"][0]["id"])
        self.assertEqual("direct", packet["verification"]["method"])
        self.assertIn(
            "actual dry-run IDs for four cases", packet["verification"]["claim_and_evidence"]
        )
        self.assertIn("with the approved R-04 table", packet["verification"]["claim_and_evidence"])
        self.assertEqual(fixture.manifest["base_sha"], packet["base_sha"])
        self.assertIn(fixture.path, packet["diff"])
        self.assertEqual({"static", "tests", "deps"}, set(packet["check_receipts"]))
        nightly = packet["check_receipts"]["tests"]
        self.assertEqual(4, nightly["stages"][0]["selection"]["completed"])
        self.assertNotIn("stdout_excerpt", nightly["commands"][0])
        self.assertNotIn("stdout_path", nightly["commands"][0])
        self.assertIn(
            "selected: [0, 2, 3]",
            run.state.facts["checks"]["tests"][-1]["commands"][0]["stdout_excerpt"],
        )
        self.assertIn(
            "expected (R-04): [2]",
            run.state.facts["checks"]["tests"][-1]["commands"][0]["stdout_excerpt"],
        )
        question = self.question("direct")
        question["test_subject"] = RETENTION_SUBJECT
        answer = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "established",
            "reason": "Dry run selected 0, 2, and 3. R-04 allows only 2.",
            "evidence": [RETENTION_REQUIREMENT, NIGHTLY_TEST],
        }
        reviewer_jobs.record_answer(run, fixture.manifest, question, main, answer)
        self.assertEqual(
            "closed", reviewer_jobs.plan_question(run, fixture.manifest, question)["action"]
        )
        self.assertEqual([reviewer_jobs.MAIN], list(run.state.attempts))

    def test_h94_cross_check_requires_independent_reference_and_isolated_context(self) -> None:
        fixture, run = self.scenario(dependent_expectations=True)
        route = submit(
            run,
            impact("critical", "Wrong selection deletes the only record copies permanently."),
            verification(
                "cross-check",
                "Nightly test repeats candidate selection. Compute expected IDs independently using R-04.",
            ),
        )
        self.assertEqual("high", route["depth"])
        self.successful_receipts(fixture, run)
        self.assertIn(
            "expected (candidate-derived): [0, 2, 3]",
            run.state.facts["checks"]["tests"][0]["commands"][0]["stdout_excerpt"],
        )
        main = self.new_attempt(run, reviewer_jobs.MAIN, "session-main", done=True)
        self.assertEqual(
            "cross-check",
            reviewer_jobs.main_packet(run, fixture.manifest, main)["verification"]["method"],
        )
        question = self.question("cross-check")
        question["test_subject"] = RETENTION_SUBJECT
        answer: dict[str, Any] = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "open",
            "reason": "verdict marker: nightly expected IDs repeat the implementation.",
            "need": "independent-review",
            "evidence": [NIGHTLY_TEST],
        }
        reviewer_jobs.record_answer(run, fixture.manifest, question, main, answer)
        planned = reviewer_jobs.plan_question(run, fixture.manifest, question)
        self.assertEqual("independent", planned["action"])
        independent_node = reviewer_jobs.question_job_id("independent", question)
        self.assertEqual(independent_node, planned["assignment"])
        worker = self.new_attempt(run, independent_node)
        with self.assertRaisesRegex(ValueError, "fresh isolated session"):
            reviewer_jobs.validate_session(run, worker, "session-main")
        reviewer_jobs.validate_session(run, worker, "session-other")
        worker.handle = "session-other"
        run.state.facts["coordinator_notes"] = ["note marker: a copy of the first conclusion"]
        run.state.facts["role_memory"] = ["memory marker: does the first verdict hold?"]
        main.evidence.append({"result": "report marker: confidence high and passed"})
        persisted = ProcessRun.model_validate_json(run.model_dump_json())
        original = persisted.state.attempts[reviewer_jobs.MAIN][0]
        resumed = persisted.state.attempts[independent_node][0]
        packet = reviewer_jobs.independent_packet(
            persisted, fixture.manifest, resumed, question, original
        )
        self.assertEqual(worker.dispatch, packet["dispatch"])
        self.assertEqual(
            {"mode": "isolated", "inherit_history": False, "include_memory": False},
            packet["session"],
        )
        for marker in (
            "verdict marker",
            "note marker",
            "memory marker",
            "report marker",
            "session-main",
        ):
            self.assertNotIn(marker, json.dumps(packet))
        self.assertEqual(question, packet["question"])
        self.assertIn(RETENTION_RULE, json.dumps(packet))

        dependent = {key: value for key, value in answer.items() if key != "need"}
        dependent.update(status="established", reason="The same nightly test passed")
        self.assertEqual(
            "open",
            reviewer_jobs.plan_question(persisted, fixture.manifest, question, dependent)["action"],
        )
        independent = {
            **dependent,
            "reason": "An independent reading of R-04 differs from the candidate's output for held records.",
            "evidence": [RETENTION_REQUIREMENT, NIGHTLY_TEST],
            "independence": {
                "source": RETENTION_REQUIREMENT,
                "method": "Calculate four expected selections from R-04 without calling the candidate.",
            },
        }
        reviewer_jobs.record_answer(persisted, fixture.manifest, question, resumed, independent)
        resumed.status = "done"
        self.assertEqual(
            "closed", reviewer_jobs.plan_question(persisted, fixture.manifest, question)["action"]
        )
        self.assertEqual(
            independent,
            reviewer_jobs.record_answer(
                persisted, fixture.manifest, question, resumed, deepcopy(independent)
            ),
        )
        self.assertEqual(2, len(persisted.state.facts["review_question_answers"]))

    def test_cross_check_keeps_the_criterion_open_for_a_mirrored_candidate_oracle(self) -> None:
        fixture, _ = self.scenario(dependent_expectations=True)
        manifest = fixture.manifest
        nightly = next(check for check in manifest["additional_checks"] if check["id"] == "tests")
        mirror_check = {**deepcopy(nightly), "id": "mirror"}
        wrapper = {**deepcopy(nightly), "id": "wrapper"}
        wrapper["execution"]["argv"][-1] += "\n# Run the same candidate-derived calculation."
        manifest["additional_checks"].extend([mirror_check, wrapper])
        fixture.rebind()
        manifest = fixture.manifest
        run = review_run(fixture)
        self.successful_receipts(fixture, run)
        original = run.state.facts["checks"]["tests"][0]
        mirror = run.state.facts["checks"]["mirror"][0]
        wrapped = run.state.facts["checks"]["wrapper"][0]
        self.assertNotEqual(original["attempt_id"], mirror["attempt_id"])
        self.assertEqual(original["commands"][0]["argv"], mirror["commands"][0]["argv"])
        self.assertEqual(
            original["commands"][0]["stdout_excerpt"], mirror["commands"][0]["stdout_excerpt"]
        )
        self.assertNotEqual(original["commands"][0]["argv"], wrapped["commands"][0]["argv"])
        self.assertEqual(
            original["commands"][0]["stdout_excerpt"], wrapped["commands"][0]["stdout_excerpt"]
        )

        question = self.question("cross-check")
        question["test_subject"] = RETENTION_SUBJECT
        worker = self.new_attempt(run, "reviewer-independent:retention-ids")
        for source, compared in (
            ({"kind": "tool", "tool_id": "mirror", "command_index": 0}, [NIGHTLY_TEST]),
            ({"kind": "tool", "tool_id": "wrapper", "command_index": 0}, [NIGHTLY_TEST]),
            (NIGHTLY_TEST, []),
            (fixture.evidence, [NIGHTLY_TEST]),
        ):
            with self.subTest(source=source):
                answer = {
                    "question_id": question["id"],
                    "criterion_id": question["criterion_id"],
                    "status": "established",
                    "reason": "The candidate-derived assertion passed.",
                    "evidence": [source, *compared, RETENTION_REQUIREMENT],
                    "independence": {
                        "source": source,
                        "method": "Invoke the candidate to compute the expected selection.",
                    },
                }
                plan = reviewer_jobs.plan_question(run, manifest, question, answer)
                self.assertEqual("open", plan["action"])
                self.assertNotIn("answer", plan)
                with self.assertRaisesRegex(ValueError, "pinned requirement or baseline source"):
                    reviewer_jobs.record_answer(run, manifest, question, worker, answer)
                self.assertNotIn("review_question_answers", run.state.facts)

    def test_cross_check_accepts_logged_calculation_from_a_pinned_requirement(self) -> None:
        fixture, _ = self.scenario(dependent_expectations=True)
        manifest = fixture.manifest
        nightly = next(check for check in manifest["additional_checks"] if check["id"] == "tests")
        program = nightly["execution"]["argv"][-1]
        approved = (
            "cases = [(False, False), (False, True), (True, False), (True, True)]\n"
            "print('expected (R-04):', [i for i, (expired, hold) in enumerate(cases) "
            "if expired and not hold])\n"
            f"{program.splitlines()[-1]}\n"
        )
        argv = [sys.executable, "-B", "verify.py"]
        for name, body in (("nightly", program), ("independent", approved)):
            directory = fixture.root / name
            directory.mkdir()
            (directory / "verify.py").write_text(body, encoding="utf-8")
        nightly["execution"].update(argv=argv, cwd="nightly", inputs=["nightly/verify.py"])
        manifest["additional_checks"].append(
            {
                **nightly,
                "id": "calculation",
                "execution": {
                    **nightly["execution"],
                    "cwd": "independent",
                    "inputs": ["independent/verify.py"],
                },
            }
        )
        fixture.rebind()
        manifest = fixture.manifest
        run = review_run(fixture)
        self.successful_receipts(fixture, run)
        observed = run.state.facts["checks"]["tests"][0]["commands"][0]
        calculated = run.state.facts["checks"]["calculation"][0]["commands"][0]
        self.assertEqual(observed["argv"], calculated["argv"])
        self.assertNotEqual(observed["cwd"], calculated["cwd"])
        self.assertIn("expected (candidate-derived): [0, 2, 3]", observed["stdout_excerpt"])
        self.assertIn("expected (R-04): [2]", calculated["stdout_excerpt"])

        question = self.question("cross-check")
        question["test_subject"] = RETENTION_SUBJECT
        answer = {
            "question_id": question["id"],
            "criterion_id": question["criterion_id"],
            "status": "established",
            "reason": "R-04 expects [2]. Candidate selected [0, 2, 3].",
            "evidence": [
                RETENTION_REQUIREMENT,
                NIGHTLY_TEST,
                {"kind": "tool", "tool_id": "calculation", "command_index": 0},
            ],
            "independence": {
                "source": RETENTION_REQUIREMENT,
                "method": "Compute expected IDs from R-04.",
            },
        }
        worker = self.new_attempt(run, "reviewer-independent:retention-ids")
        reviewer_jobs.record_answer(run, manifest, question, worker, answer)
        worker.status = "done"
        self.assertEqual("closed", reviewer_jobs.plan_question(run, manifest, question)["action"])

    def test_targeted_continuation_keeps_finding_id_session_and_one_result(self) -> None:
        fixture, run = self.scenario()
        submit(
            run,
            impact("material", "The consumer can receive an incomplete list that can be reloaded."),
            verification("trace", "Follow list selection to the intended consumer."),
        )
        main = self.new_attempt(run, reviewer_jobs.MAIN, "same-session", done=True)
        question = self.question("trace")
        question["critical"] = False
        answer: dict[str, Any] = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "open",
            "reason": "The first pass traced a neighboring consumer.",
            "need": "reading",
            "evidence": [fixture.evidence],
        }
        reviewer_jobs.record_answer(run, fixture.manifest, question, main, answer)
        plan = reviewer_jobs.plan_question(run, fixture.manifest, question)
        self.assertEqual("targeted", plan["action"])
        node = reviewer_jobs.question_job_id("targeted", question)
        self.assertEqual(node, plan["assignment"])
        worker = self.new_attempt(run, node)
        with self.assertRaisesRegex(ValueError, "continue the main Reviewer session"):
            reviewer_jobs.validate_session(run, worker, "new-session")
        reviewer_jobs.validate_session(run, worker, "same-session")
        packet = reviewer_jobs.targeted_packet(
            run,
            fixture.manifest,
            worker,
            question,
            main,
            [
                {
                    "finding_id": "OWN-42",
                    "evidence": [fixture.evidence],
                    "description": "Prior finding",
                }
            ],
        )
        self.assertEqual("OWN-42", packet["confirmed_findings"][0]["finding_id"])
        self.assertEqual({"mode": "continue", "handle": main.handle}, packet["session"])
        self.assertEqual(plan, reviewer_jobs.plan_question(run, fixture.manifest, question))
        worker.handle = main.handle
        worker.status = "running"
        other = self.new_attempt(run, "reviewer-targeted:other-question")
        with self.assertRaisesRegex(ValueError, "already has an active assignment"):
            reviewer_jobs.validate_session(run, other, "same-session")
        open_answer = {**answer, "reason": "The pinned consumer source is insufficient."}
        with self.assertRaisesRegex(ValueError, "does not belong"):
            reviewer_jobs.record_answer(
                run,
                fixture.manifest,
                question,
                worker,
                {**open_answer, "criterion_id": "SYS-INTENT"},
            )
        reviewer_jobs.record_answer(run, fixture.manifest, question, worker, open_answer)
        worker.status = "done"
        self.assertEqual(
            "open", reviewer_jobs.plan_question(run, fixture.manifest, question)["action"]
        )
        self.assertEqual(1, len(run.state.attempts[node]))

    def test_low_execution_uses_an_existing_receipt_or_addressed_tester(self) -> None:
        fixture, run = self.scenario(completed=1)
        submit(
            run,
            impact("minor", "Only the caption decoration changes."),
            verification("direct", "Compare the observed result with the requirement."),
        )
        question = self.question("direct")
        question["critical"] = False
        question["test_subject"] = RETENTION_SUBJECT
        answer: dict[str, Any] = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "open",
            "reason": "Need the specific dry-run results.",
            "need": "execution",
            "check_id": "tests",
            "evidence": [],
        }
        self.assertEqual(
            "tester", reviewer_jobs.plan_question(run, fixture.manifest, question, answer)["action"]
        )
        self.successful_receipts(fixture, run)
        plan = reviewer_jobs.plan_question(run, fixture.manifest, question, answer)
        self.assertEqual("open", plan["action"])
        self.assertIn("existing receipt tests", plan["reason"])
        self.assertIn(RETENTION_TEST, plan["reason"])
        self.assertIsNone(plan["assignment"])
        receipt = run.state.facts["checks"]["tests"][0]
        self.assertEqual(1, receipt["stages"][0]["selection"]["completed"])
        self.assertEqual([RETENTION_TEST], receipt["stages"][0]["selection"]["tests"])
        self.assertEqual(1, len(receipt["commands"]))
        self.assertEqual({}, run.state.attempts)
        untyped = deepcopy(question)
        del untyped["test_subject"]
        self.assertEqual(
            "tester", reviewer_jobs.plan_question(run, fixture.manifest, untyped, answer)["action"]
        )
        evidence = {**answer, "status": "established", "evidence": [NIGHTLY_TEST]}
        del evidence["need"]
        self.assertEqual(
            "closed",
            reviewer_jobs.plan_question(run, fixture.manifest, question, evidence)["action"],
        )
        wrong_tool = {"kind": "tool", "tool_id": "static", "command_index": 0}
        self.assertEqual(
            "open",
            reviewer_jobs.plan_question(
                run, fixture.manifest, question, {**evidence, "evidence": [wrong_tool]}
            )["action"],
        )
        with self.assertRaisesRegex(ValueError, "stage outside the pinned check"):
            reviewer_jobs.validate_question(
                run,
                fixture.manifest,
                {**question, "test_subject": {**RETENTION_SUBJECT, "stage_id": "static"}},
            )
        run.state.facts["checks"]["tests"][-1]["commands"][0]["argv"] = ["/usr/bin/true"]
        with self.assertRaisesRegex(ValueError, "command differs from pinned plan"):
            reviewer_jobs.plan_question(run, fixture.manifest, question, evidence)

    def test_neighbor_or_counts_only_pass_schedules_addressed_tester(self) -> None:
        for observed in ("expired entries without legal hold", None):
            with self.subTest(observed=observed):
                fixture, run = self.scenario(observed_test=observed, completed=1)
                receipt = self.run_check(fixture, "tests")
                run.state.facts["checks"] = {"tests": [receipt]}
                self.assertEqual("PASS", receipt["status"])
                self.assertEqual(1, receipt["stages"][0]["selection"]["completed"])
                self.assertEqual(
                    [observed] if observed else None, receipt["stages"][0]["selection"].get("tests")
                )
                question = self.question("direct")
                question["test_subject"] = RETENTION_SUBJECT
                assessment = {
                    "question_id": question["id"],
                    "criterion_id": "R-04",
                    "status": "open",
                    "reason": "Need observed candidate output for all expiry and hold combinations.",
                    "need": "execution",
                    "check_id": "tests",
                    "evidence": [],
                }
                plan = reviewer_jobs.plan_question(run, fixture.manifest, question, assessment)
                self.assertEqual("tester", plan["action"])
                self.assertEqual("reviewer-tester:retention-ids", plan["assignment"])
                self.assertEqual(RETENTION_SUBJECT, plan["question"]["test_subject"])
                overclaim = {**assessment, "status": "established", "evidence": [NIGHTLY_TEST]}
                del overclaim["need"]
                self.assertEqual(
                    "tester",
                    reviewer_jobs.plan_question(run, fixture.manifest, question, overclaim)[
                        "action"
                    ],
                )
                tester = self.new_attempt(run, "reviewer-tester:retention-ids", done=True)
                unavailable = {
                    **assessment,
                    "reason": "Addressed test environment unavailable.",
                    "need": "unavailable",
                }
                reviewer_jobs.record_answer(run, fixture.manifest, question, tester, unavailable)
                self.assertEqual(
                    "open",
                    reviewer_jobs.plan_question(run, fixture.manifest, question, assessment)[
                        "action"
                    ],
                )
                self.assertEqual(1, len(receipt["commands"]))

    def test_zero_execution_receipt_does_not_count_as_the_named_test(self) -> None:
        fixture, run = self.scenario(completed=0)
        receipt = self.run_check(fixture, "tests")
        self.assertEqual("BLOCKED", receipt["status"])
        self.assertEqual(0, receipt["stages"][0]["selection"]["completed"])
        self.assertTrue(receipt["stages"][0]["launched"])
        run.state.facts["checks"] = {"tests": [receipt]}
        question = self.question("direct")
        question["test_subject"] = RETENTION_SUBJECT
        answer = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "open",
            "reason": "No test case executed.",
            "need": "execution",
            "evidence": [],
        }
        plan = reviewer_jobs.plan_question(run, fixture.manifest, question, answer)
        self.assertEqual("tester", plan["action"])

    def test_named_test_subject_allows_sufficient_source_evidence(self) -> None:
        fixture, run = self.scenario()
        question = self.question("trace")
        question["test_subject"] = RETENTION_SUBJECT
        answer = {
            "question_id": question["id"],
            "criterion_id": "R-04",
            "status": "established",
            "reason": "The changed selection condition includes a held expired entry.",
            "evidence": [fixture.evidence],
        }
        self.assertEqual(
            "closed", reviewer_jobs.plan_question(run, fixture.manifest, question, answer)["action"]
        )

    def test_named_selection_must_be_cited_from_its_composite_stage(self) -> None:
        fixture = self.enterContext(check_fixture())
        manifest = fixture.manifest
        receipt = fixture.run("check", "first-pass")
        run = ProcessRun(
            run_id=manifest["review_id"],
            process="code-review",
            subject={"manifest": manifest},
            definitions={},
            handlers={},
            state=ProcessState(phase="review-intake", facts={"checks": {"check": [receipt]}}),
            revision=1,
        )
        question = self.question("direct")
        question["criterion_id"] = "SYS-INTENT"
        question["evidence"] = []
        question["test_subject"] = {
            "check_id": "check",
            "stage_id": "unit",
            "test": "late response",
        }
        answer = {
            "question_id": question["id"],
            "criterion_id": "SYS-INTENT",
            "status": "established",
            "reason": "The executed late response test verifies the consumer result.",
            "evidence": [{"kind": "tool", "tool_id": "check", "command_index": 0}],
        }
        wrong_stage = reviewer_jobs.plan_question(run, manifest, question, answer)
        self.assertEqual("open", wrong_stage["action"])
        self.assertIsNone(wrong_stage["assignment"])
        correct = {**answer, "evidence": [{"kind": "tool", "tool_id": "check", "command_index": 1}]}
        self.assertEqual(
            "closed", reviewer_jobs.plan_question(run, manifest, question, correct)["action"]
        )
        self.assertEqual(["format", "unit"], fixture.commands.runs())

    def test_k51_direct_packet_can_run_while_depth_awaits_impact(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        fixture = ProtocolFixture(root, mode="branch", path="compat.toml")
        diff = (
            b"diff --git a/compat.toml b/compat.toml\n"
            b"--- a/compat.toml\n"
            b"+++ b/compat.toml\n"
            b"@@ -1 +1 @@\n"
            b'-encoding = "windows-1251"\n'
            b'+encoding = "utf-8"\n'
        )
        Path(fixture.manifest["diff_file"]).write_bytes(diff)
        fixture.manifest["diff_sha256"] = sha256(diff).hexdigest()
        fixture.manifest["context"]["requirements"] = [
            {"id": "C-18", "source_id": "task", "text": "Set the CSV export encoding to UTF-8."}
        ]
        fixture.rebind()
        run = review_run(fixture)
        decisions.record_decisions(
            run,
            fixture.manifest,
            {
                "answers": {
                    decisions.VERIFICATION_SCOPE: verification(
                        "direct", "Compare encoding with C-18."
                    )
                },
                "unresolved": {
                    decisions.PRODUCT_IMPACT: {
                        "reason": "Recipient is unknown.",
                        "missing": ["recipient", "replay support"],
                    }
                },
            },
        )
        main = self.new_attempt(run, reviewer_jobs.MAIN)
        packet = reviewer_jobs.main_packet(run, fixture.manifest, main)
        self.assertEqual("direct", packet["verification"]["method"])
        self.assertIn("C-18", packet["verification"]["claim_and_evidence"])
        self.assertIn('+encoding = "utf-8"', packet["diff"])
        self.assertIsNone(packet["route"]["depth"])
