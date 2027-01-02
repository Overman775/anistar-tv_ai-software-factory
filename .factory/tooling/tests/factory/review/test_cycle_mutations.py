"""Executable controls for the Review mutation assignment and separate physical results."""

import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import pytest

from factory.graphs.definition import load
from factory.graphs.program import compile_program
from factory.paths import FACTORY_ROOT
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.processes.routing import Offer
from factory.project.project import review_snapshot
from factory.review import command_execution, decisions, local_snapshot, mutations, reviewer_jobs
from factory.review.mutations.contracts import CommandRef
from factory.runtime.command_worker import project_check_resource
from factory.runtime.workflow_core import digest, read_json

PRODUCT = """\
import sqlite3

def deliver(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, points INTEGER)")
        db.execute("INSERT OR IGNORE INTO orders VALUES ('same', 100)")
    return True

def balance(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT points FROM orders").fetchone()[0]

def quote(price):
    return price - 100 if price >= 1000 else price
"""

CHECKS = """\
import json
import sys
import tempfile
from pathlib import Path
import product

mode = sys.argv[1]
if mode.startswith("balance"):
    path = Path(tempfile.gettempdir()) / (mode + ".sqlite")
    assert not path.exists()
    assert product.deliver(path)
    assert product.deliver(path)
    actual, expected, scenario = product.balance(path), 100, "S1"
    if mode == "balance-unit":
        expected = actual
else:
    actual, expected, scenario = product.quote(1000), 900, "S2"
if mode.endswith("obs"):
    print("FACTORY_MUTATION_ACTIVATION " + json.dumps(
        {"scenario_id": scenario, "observed": str(actual)}))
    sys.exit(0)
tests = [mode]
if mode == "balance-e2e":
    assert product.quote(999) == 999
    tests.append("neighbor")
print("FACTORY_TEST_SELECTION " + json.dumps(
    {"mode": "full", "selected": len(tests), "completed": len(tests), "tests": tests}))
if actual != expected:
    print("FACTORY_MUTATION_ASSERTION " + json.dumps({
        "scenario_id": scenario, "test": mode, "assertion": mode + " assertion",
        "expected": str(expected), "observed": str(actual)}))
    sys.exit(1)
"""

INSERT = """        db.execute("INSERT OR IGNORE INTO orders VALUES ('same', 100)")"""
DOUBLE = """        db.execute("INSERT INTO orders VALUES ('same', 100) ON CONFLICT(id) DO UPDATE SET points=points+100")"""


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def command(key: str, script: str = "checks.py") -> dict[str, Any]:
    return {
        "id": key,
        "kind": "static" if key.endswith("obs") else "tests",
        "method": f"Execute {key}",
        "level": "final",
        "execution": {
            "argv": [sys.executable, "-B", script, key],
            "cwd": ".",
            "timeout_seconds": 10,
        },
    }


def scenario(key: str, subject: str, expected: str, activated: str, *levels: str) -> dict[str, Any]:
    observer = subject + "-obs"
    return {
        "id": key,
        "finding_id": f"F-{key}",
        "requirement_id": "R-01",
        "expectation_source": "R-01 independent example",
        "expected": expected,
        "activated": activated,
        "trigger": "Deliver the same order across reopen" if key == "S1" else "Quote 1000",
        "fault": f"Fault in {subject}",
        "activation": {"tool_id": observer, "stage_id": observer},
        "paths": ["product.py"],
        "tests": [
            {
                "tool_id": (test := f"{subject}-{level}"),
                "stage_id": test,
                "test": test,
                "assertion": test + " assertion",
                "level": level,
            }
            for level in levels or ("unit",)
        ],
    }


def fault(old: str, new: str) -> dict[str, Any]:
    lines = (PRODUCT + "\n# Checked candidate baseline\n").splitlines()
    line = lines.index(old)
    diff = (
        "diff --git a/product.py b/product.py\n--- a/product.py\n+++ b/product.py\n"
        f"@@ -{line},3 +{line},3 @@\n {lines[line - 1]}\n-{old}\n+{new}\n {lines[line + 1]}\n"
    )
    return {"diff": diff, "sha256": digest(diff.encode()), "paths": ["product.py"]}


def answer(probability: float, **fields: Any) -> dict[str, Any]:
    return {
        "answer": {
            "probability": probability,
            "source": "Reviewer",
            "reason": "Scoped sensitivity",
        },
        **fields,
    }


class MutationTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        git(self.root, "init", "-q")
        self.product = self.root / "product.py"
        self.product.write_text(PRODUCT)
        (self.root / "checks.py").write_text(CHECKS)
        (self.root / "AGENTS.md").write_text("Loyalty project rules.\n")
        profile = self.root / ".factory/project/project.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text("id: loyalty\n")
        (self.root / ".gitignore").write_text(".factory/memory/\n*.sqlite\n")
        git(self.root, "add", ".")
        git(
            self.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "baseline",
        )
        self.candidate = PRODUCT + "\n# Checked candidate baseline\n"
        self.product.write_text(self.candidate)
        local = local_snapshot.capture(self.root, base=None, scope=None)
        self.manifest: dict[str, Any] = {
            "schema_version": "5",
            "review_id": "review-loyalty",
            "mode": "local",
            "base_sha": local["base_sha"],
            "head_sha": local["head_sha"],
            "scope_hash": "a" * 64,
            "snapshot_id": local["id"],
            "local_snapshot": local,
            "scope_files": list(local["files"]),
            "context": {"requirements": [{"id": "R-01", "text": "One order awards 100 points"}]},
            "assignments": [],
            "project_policy": review_snapshot(self.root, local["base_sha"]),
            "checks": [
                command(key, str(self.root / "checks.py")) if key == "balance-obs" else command(key)
                for key in (
                    "balance-obs",
                    "balance-unit",
                    "balance-e2e",
                    "threshold-obs",
                    "threshold-unit",
                )
            ],
        }
        self.author_requirements = {
            "profile": "author-profile",
            "instructions": "pinned",
            "context": "task",
        }
        self.process = ProcessRun(
            run_id="review-loyalty",
            process="code-review",
            state=ProcessState(phase="verification"),
            revision=0,
            definitions={},
            handlers={},
            subject={
                "manifest": self.manifest,
                "workspace": str(self.root),
                "mutation_author_requirements": self.author_requirements,
            },
        )
        self.process.state.attempts[reviewer_jobs.MAIN] = [
            Attempt(
                role="reviewer",
                node=reviewer_jobs.MAIN,
                dispatch="reviewer-dispatch",
                number=1,
                status="done",
                handle="reviewer-session",
            )
        ]
        self.process.state.facts["checks"] = {}
        for check in self.manifest["checks"]:
            key = check["id"]
            with command_execution.project_checks(
                self.root, self.manifest, key, "baseline"
            ) as marker:
                receipt = command_execution.run_check(
                    self.root, self.manifest, key, "baseline", marker=marker
                )
            self.assertEqual(receipt["status"], "PASS")
            self.process.state.facts["checks"][key] = [receipt]
        choices = {
            "review-product-impact": ("critical", {"critical": 1.0, "material": 0.0, "minor": 0.0}),
            "review-verification-scope": (
                "cross-check",
                {"direct": 0.0, "trace": 0.0, "cross-check": 1.0},
            ),
        }
        decisions.record_decisions(
            self.process,
            self.manifest,
            {
                "answers": {
                    key: {
                        "choice": choice,
                        "probabilities": probabilities,
                        "confidence": 1.0,
                        "source": "Reviewer",
                        "reason": "Durable wrong balance",
                    }
                    for key, (choice, probabilities) in choices.items()
                }
            },
        )

    def author(self, handle: str = "author-session") -> dict[str, Any]:
        return {
            **self.author_requirements,
            "handle": handle,
            "snapshot_id": self.manifest["snapshot_id"],
            "role": "implementer",
        }

    def prepare(
        self, scenarios: list[dict[str, Any]], answers: dict[str, Any], **extra: Any
    ) -> dict[str, Any]:
        return mutations.prepare(
            self.process,
            self.manifest,
            {
                "snapshot_id": self.manifest["snapshot_id"],
                "scenarios": scenarios,
                "decisions": answers,
                **extra,
            },
        )

    def patches(
        self, batch: dict[str, Any], patches: dict[str, Any], handle: str = "author-session"
    ) -> None:
        dispatch = batch["author"]["dispatch"]
        self.submit("bind", dispatch=dispatch, session=self.author(handle))
        self.submit("patches", dispatch=dispatch, handle=handle, patches=patches)
        mutations.clean_author_copy(self.process, self.root)

    def submit(self, action: str, **fields: Any) -> dict[str, Any]:
        return mutations.submit(self.process, self.manifest, {"action": action, **fields})

    def record(self, action: str, **fields: Any) -> dict[str, Any]:
        return mutations.record(self.process, self.manifest, {"action": action, **fields})

    def claim(self, key: str, request: str = "original") -> str:
        return str(self.record("claim", scenario_id=key, request=request)["attempt"]["id"])

    def execute(self, key: str, attempt: str) -> dict[str, Any]:
        return mutations.execute(self.process, self.manifest, self.root, key, attempt)

    def offer(self) -> Offer:
        definitions = load(FACTORY_ROOT / "graphs", "mutation-testing")
        graph = compile_program("mutation-testing", definitions, mutations.operations())
        offered = graph.run(self.process)
        assert isinstance(offered, Offer)
        return offered

    @pytest.mark.level("integration")
    def test_batch_preserves_accepted_result_when_sibling_receipt_is_missing(self) -> None:
        s1, s2 = scenario("S1", "balance", "100", "200"), scenario("S2", "threshold", "900", "1000")
        s3, s4 = {**s2, "id": "S3"}, {**s2, "id": "S4"}
        answers = {
            "S1": answer(1.0),
            "S2": answer(1.0),
            "S4": answer(0.5),
            "S3": answer(0.0, disposition={"kind": "alternative", "reason": "Use other evidence"}),
        }
        initial = self.prepare([s1, s2, s3, s4], answers, author=self.author())
        self.assertEqual(initial, self.prepare([s1, s2, s3, s4], answers, author=self.author()))
        batch = initial["batch"]
        self.assertEqual(self.offer(), Offer("mutation-author", "implementer"))
        self.assertEqual(batch["approved"], ["S1", "S2"])
        self.assertEqual(batch["author"]["preferred_handle"], "author-session")
        self.assertEqual(batch["reviewer"]["handle"], "reviewer-session")
        self.assertEqual(
            sum(
                attempt.role == "implementer"
                for attempts in self.process.state.attempts.values()
                for attempt in attempts
            ),
            1,
        )
        packet = mutations.author_copy(self.process, self.manifest, self.root)
        self.assertEqual([item["id"] for item in packet["scenarios"]], ["S1", "S2"])
        copy = Path(packet["path"])
        (copy / "product.py").write_text("author temporary edit")
        self.patches(
            batch,
            {
                "S1": fault(INSERT, DOUBLE),
                "S2": fault(
                    "    return price - 100 if price >= 1000 else price",
                    "    return price - 100 if price > 1000 else price",
                ),
            },
        )
        self.assertEqual(self.offer(), Offer("mutation-execute"))
        self.assertFalse(copy.exists())

        first = self.claim("S1")
        self.assertEqual(first, self.claim("S1"))
        self.assertTrue(mutations.has_unsettled_execution(self.process))
        self.process.state.terminal = "cancelled"
        with self.assertRaisesRegex(ValueError, "Cannot start mutation execution"):
            self.execute("S1", first)
        self.process.state.terminal = None
        s1_receipt = self.execute("S1", first)
        self.assertEqual(s1_receipt["baseline"][0]["activation"]["observed"], "100")
        self.assertEqual(s1_receipt["mutant"][0]["activation"]["observed"], "200")
        evidence = self.record("result", result=s1_receipt)
        self.assertEqual(evidence["scenarios"]["S1"]["outcome"], "survived")
        published = evidence["scenarios"]["S1"]["attempts"][0]["result"]
        self.assertEqual(
            s1_receipt["baseline"][0]["stdout_sha256"], published["baseline"][0]["stdout_sha256"]
        )
        self.assertNotIn("stdout_excerpt", published["baseline"][0])
        self.assertNotIn("stderr_excerpt", published["mutant"][0])

        second = self.claim("S2")
        earlier_delivery = self.process.model_copy(deep=True)
        self.assertIsNone(mutations.reconcile(self.process, self.manifest, self.root, "S2", second))
        missing = self.record("missing", scenario_id="S2", attempt_id=second, reason="No receipt")
        self.assertEqual(missing["scenarios"]["S2"]["reason"], "No receipt")
        self.assertEqual(self.offer(), Offer("mutation-reconcile"))
        self.assertEqual(missing["scenarios"]["S1"]["attempts"][0]["result"], published)
        self.assertEqual(
            self.process.state.facts[mutations.KEY]["attempts"]["S1"][0]["result"], s1_receipt
        )
        self.process = ProcessRun.model_validate_json(self.process.model_dump_json())
        with self.assertRaisesRegex(ValueError, "Reconcile the original"):
            self.claim("S2", "too-early")
        self.assertIsNone(
            mutations.reconcile(self.process, self.manifest, self.root, "S2", second, stopped=True)
        )
        self.record("stopped", scenario_id="S2", attempt_id=second, reason="No launch journal")

        with self.assertRaisesRegex(ValueError, "No receipt"):
            mutations.execute(earlier_delivery, self.manifest, self.root, "S2", second)
        recovered = self.claim("S2", "after-stop")
        s2_receipt = self.execute("S2", recovered)
        self.assertEqual(
            s2_receipt, mutations.reconcile(self.process, self.manifest, self.root, "S2", recovered)
        )
        evidence = self.record("result", result=s2_receipt)
        self.assertEqual(evidence["scenarios"]["S2"]["outcome"], "detected")
        self.assertEqual(self.offer(), Offer("mutation-review", "reviewer"))
        conclusions = {
            "S1": {
                "outcome": "defect",
                "reason": "The wrong balance survived",
                "attempt_ids": [first],
            },
            "S2": {
                "outcome": "sufficient",
                "reason": "Threshold assertion failed",
                "attempt_ids": [recovered],
            },
        }
        with self.assertRaisesRegex(ValueError, "original main Reviewer"):
            self.submit("review", handle="different", conclusions=conclusions)
        final = self.submit("review", handle="reviewer-session", conclusions=conclusions)
        self.assertEqual(final["defects"], ["S1"])
        self.assertCountEqual(final["open"], ["S3", "S4"])
        self.assertFalse(final["active"])
        self.assertEqual(self.product.read_text(), self.candidate)
        self.assertEqual((self.root / "checks.py").read_text(), CHECKS)

    @pytest.mark.level("integration")
    def test_end_to_end_detection_keeps_explicit_unit_requirement_open(self) -> None:
        s1 = {**scenario("S1", "balance", "100", "200", "unit", "e2e"), "required_level": "unit"}
        state = self.prepare(
            [s1], {"S1": answer(1.0)}, author={**self.author(), "snapshot_id": "f" * 64}
        )
        self.assertEqual(state["batch"]["author"]["mode"], "new")
        self.assertIn("different candidate", state["batch"]["author"]["reason"])
        dispatch = state["batch"]["author"]["dispatch"]
        with self.assertRaisesRegex(ValueError, "requires a new session"):
            self.submit("bind", dispatch=dispatch, session=self.author())
        self.patches(state["batch"], {"S1": fault(INSERT, DOUBLE)}, handle="new-author-session")
        status = self.record("result", result=self.execute("S1", self.claim("S1")))
        self.assertEqual(status["scenarios"]["S1"]["outcome"], "level_missing")
        self.assertEqual(status["open"], ["S1"])

    @pytest.mark.level("integration")
    @pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
    def test_unconfirmed_exit_keeps_mutation_reserved_until_reconciliation(self) -> None:
        from factory.review.mutations import worker

        state = self.prepare([scenario("S1", "balance", "100", "200")], {"S1": answer(1.0)})
        self.patches(state["batch"], {"S1": fault(INSERT, DOUBLE)})
        attempt = self.claim("S1")
        args = (self.process, self.manifest, self.root, "S1", attempt)
        with (
            patch.object(worker, "require_group_exit", side_effect=ValueError("exit uncertain")),
            self.assertRaisesRegex(ValueError, "exit uncertain"),
        ):
            self.execute("S1", attempt)
        saved = read_json(worker._journal(self.root, self.process) / f"{attempt}.json")
        workspace = Path(saved["workspace"])
        self.addCleanup(worker._cleanup, str(workspace))
        self.assertIsNone(saved["result"])
        self.assertGreater(saved["child_pid"], 0)
        with (
            patch.object(worker, "_worker_live", return_value=False),
            patch.object(worker, "group_live", side_effect=[True, False]),
        ):
            with self.assertRaisesRegex(ValueError, "command remains live"):
                mutations.reconcile(*args, stopped=True)
            self.assertTrue(workspace.is_dir())
            with self.assertRaisesRegex(ValueError, "unresolved owner"):
                with project_check_resource(self.root, "another"):
                    self.fail("The original command still owns the reservation")
            self.assertIsNone(mutations.reconcile(*args, stopped=True))
        self.assertFalse(workspace.exists())
        with project_check_resource(self.root, "another") as marker:
            self.assertFalse(marker.exists())

    @pytest.mark.level("integration")
    def test_equal_mutant_balance_does_not_establish_sensitivity(self) -> None:
        s1 = scenario("S1", "balance", "100", "200")
        state = self.prepare([s1], {"S1": answer(1.0)})
        neutral = """        db.execute("INSERT INTO orders VALUES ('same', 100) ON CONFLICT(id) DO NOTHING")"""
        self.patches(state["batch"], {"S1": fault(INSERT, neutral)})
        result = self.execute("S1", self.claim("S1"))
        self.assertEqual(result["mutant"][0]["activation"]["observed"], "100")
        self.assertEqual(self.record("result", result=result)["scenarios"]["S1"]["outcome"], "open")

    def _threshold_receipt(self) -> dict[str, Any]:
        state = self.prepare([scenario("S2", "threshold", "900", "1000")], {"S2": answer(1.0)})
        self.patches(
            state["batch"],
            {
                "S2": fault(
                    "    return price - 100 if price >= 1000 else price",
                    "    return price - 100 if price > 1000 else price",
                )
            },
        )
        return self.execute("S2", self.claim("S2"))

    @pytest.mark.level("integration")
    def test_target_failure_must_be_the_only_reason_for_a_nonzero_exit(self) -> None:
        receipt = self._threshold_receipt()
        self.assertEqual(receipt["mutant"][-1]["status"], "FAIL")
        for case in ("green", "mixed", "unexecuted", "baseline"):
            with self.subTest(case=case):
                invalid = deepcopy(receipt)
                last = invalid["mutant"][-1]
                failures = last["target_failures"]
                if case == "green":
                    last.update(status="PASS", exit_code=0)
                elif case == "mixed":
                    failures.append({**failures[0], "assertion": "an unrelated assertion"})
                elif case == "unexecuted":
                    last["selection"]["tests"] = ["unrelated"]
                else:
                    invalid["baseline"][-1]["target_failures"] = failures
                with self.assertRaisesRegex(ValueError, "stop"):
                    mutations.record(
                        deepcopy(self.process),
                        self.manifest,
                        {"action": "result", "result": invalid},
                    )
        status = self.record("result", result=receipt)
        self.assertEqual(status["scenarios"]["S2"]["outcome"], "detected")

    @pytest.mark.level("integration")
    def test_one_failing_test_does_not_fail_every_test_in_its_stage(self) -> None:
        s1 = scenario("S1", "balance", "100", "200", "e2e")
        s1["tests"].append(
            {**s1["tests"][0], "test": "neighbor", "assertion": "neighbor ref", "level": "unit"}
        )
        s1["required_level"] = "unit"
        state = self.prepare([s1], {"S1": answer(1.0)})
        self.patches(state["batch"], {"S1": fault(INSERT, DOUBLE)})
        receipt = self.execute("S1", self.claim("S1"))
        self.assertEqual(receipt["mutant"][-1]["selection"]["tests"], ["balance-e2e", "neighbor"])
        status = self.record("result", result=receipt)
        self.assertEqual(status["scenarios"]["S1"]["outcome"], "level_missing")

    def _update_threshold_check(self, **execution: Any) -> None:
        spec = next(check for check in self.manifest["checks"] if check["id"] == "threshold-unit")
        spec["execution"].update(execution)
        with command_execution.project_checks(
            self.root, self.manifest, "threshold-unit", "declared"
        ) as marker:
            check = command_execution.run_check(
                self.root, self.manifest, "threshold-unit", "declared", marker=marker
            )
        self.assertEqual(check["status"], "PASS")
        self.process.state.facts["checks"]["threshold-unit"] = [check]

    @pytest.mark.level("integration")
    def test_malformed_marker_cannot_erase_an_assertion_and_prove_survival(self) -> None:
        script = CHECKS.replace(
            "sys.exit(1)", "print('FACTORY_MUTATION_ASSERTION {}', file=sys.stderr)"
        )
        self._update_threshold_check(argv=[sys.executable, "-B", "-c", script, "threshold-unit"])
        receipt = self._threshold_receipt()
        stage = receipt["mutant"][-1]
        self.assertEqual(stage["exit_code"], 0)
        self.assertEqual(stage["status"], "BLOCKED")
        self.assertIn("marker", stage["error"])
        self.assertEqual(stage["target_failures"][0]["test"], "threshold-unit")
        self.assertEqual(
            self.record("result", result=receipt)["scenarios"]["S2"]["outcome"], "open"
        )

    @pytest.mark.level("integration")
    def test_missing_declared_copy_input_prevents_the_first_launch(self) -> None:
        (self.root / ".git/info/exclude").write_text("ignored.txt\n")
        (self.root / "ignored.txt").write_text("Nominally available to the original command")
        self._update_threshold_check(inputs=["ignored.txt"])
        receipt = self._threshold_receipt()
        self.assertIn("ignored.txt", receipt["error"] or "")
        self.assertEqual((receipt["baseline"], receipt["mutant"]), ([], []))
        self.assertEqual(
            self.record("result", result=receipt)["scenarios"]["S2"]["outcome"], "open"
        )

    @pytest.mark.level("integration")
    def test_mutation_requires_its_own_supported_plan_before_launch(self) -> None:
        from factory.review.mutations import worker

        item = scenario("S2", "threshold", "900", "1000")
        question = command("by-question")
        self.manifest["followup_checks"] = [question]
        other = deepcopy(item)
        other["tests"][0].update(tool_id="by-question", stage_id="by-question")
        with self.assertRaisesRegex(ValueError, "pinned Review plan"):
            self.prepare([other], {"S2": answer(1.0)})

        state = self.prepare([item], {"S2": answer(1.0)})
        self.patches(
            state["batch"],
            {
                "S2": fault(
                    "    return price - 100 if price >= 1000 else price",
                    "    return price - 100 if price > 1000 else price",
                )
            },
        )
        spec = next(check for check in self.manifest["checks"] if check["id"] == "threshold-unit")
        for index, update in enumerate(
            (
                {"argv": ["make", "test", "TARGET=test.py"], "mode": "filtered"},
                {"argv": ["make", "all"], "runner": "factory-check"},
            )
        ):
            with (
                self.subTest(update=update),
                patch.dict(spec["execution"], update),
                patch.object(worker, "run_command", side_effect=AssertionError("generic launch")),
            ):
                attempt = self.record(
                    "claim",
                    scenario_id="S2",
                    request=f"controller-{index}",
                    repeat_reason="Check a distinct controller contract",
                )["attempt"]["id"]
                result = self.execute("S2", attempt)
                self.assertIn("verified checker report", result["error"])
                self.assertEqual(result["baseline"], [])
                self.assertEqual(result["mutant"], [])
                self.assertEqual(
                    self.record("result", result=result)["scenarios"]["S2"]["outcome"], "open"
                )

    @pytest.mark.level("integration")
    def test_repeated_legacy_receipt_keeps_its_original_shape(self) -> None:
        receipt = self._threshold_receipt()
        self.assertEqual(receipt["mutant"][-1]["status"], "FAIL")
        self.record("result", result=receipt)
        saved = self.process.state.facts[mutations.KEY]["attempts"]["S2"][0]["result"]
        for command in [*saved["baseline"], *saved["mutant"]]:
            self.assertFalse(command.pop("observations", []))
        legacy = deepcopy(saved)
        self.record("result", result=legacy)
        self.assertEqual(
            self.process.state.facts[mutations.KEY]["attempts"]["S2"][0]["result"], legacy
        )

    @pytest.mark.level("integration")
    def test_blocked_activation_cannot_prove_a_completed_mutation(self) -> None:
        s1 = scenario("S1", "balance", "100", "200", "unit", "e2e")
        state = self.prepare([s1], {"S1": answer(1.0)})
        self.patches(state["batch"], {"S1": fault(INSERT, DOUBLE)})
        original = self.execute("S1", self.claim("S1"))
        for lane in ("baseline", "mutant"):
            stopped = deepcopy(original)
            stopped[lane][0].update(status="BLOCKED", exit_code=-9)
            with self.assertRaisesRegex(ValueError, "stop"):
                self.record("result", result=stopped)
        invalid = deepcopy(original)
        invalid["mutant"][-1]["selection"]["tests"].append("unexecuted")
        with self.assertRaisesRegex(ValueError, "contradicts"):
            self.record("result", result=invalid)
        self.assertEqual(
            self.record("result", result=original)["scenarios"]["S1"]["outcome"], "detected"
        )

    @pytest.mark.level("integration")
    def test_observed_intermittence_and_baseline_failure_are_distinguished(self) -> None:
        s1 = scenario("S1", "balance", "100", "200", "unit", "e2e")
        state = self.prepare([s1], {"S1": answer(1.0)})
        self.patches(state["batch"], {"S1": fault(INSERT, DOUBLE)})
        original = self.execute("S1", self.claim("S1"))
        self.assertEqual(
            self.record("result", result=original)["scenarios"]["S1"]["outcome"], "detected"
        )

        def witnessed_earlier(request: str) -> dict[str, Any]:
            claimed = self.record(
                "claim",
                scenario_id="S1",
                request=request,
                repeat_reason="Observed conflicting exits",
            )["attempt"]["id"]
            observed = {**deepcopy(original), "attempt_id": claimed}
            for lane in ("baseline", "mutant"):
                for item in observed[lane]:
                    command = CommandRef(tool_id=item["tool_id"], stage_id=item["stage_id"])
                    item["execution_id"] = mutations.execution_identity(claimed, lane, command)
            return observed

        surviving = witnessed_earlier("confirmed-green")
        surviving["mutant"][-1].update(status="PASS", exit_code=0, target_failures=[])
        result = self.record("result", result=surviving)["scenarios"]["S1"]
        self.assertEqual(result["outcome"], "intermittent")
        self.assertEqual(len(result["attempt_ids"]), 2)
        self.assertEqual(
            self.record("result", result=original)["scenarios"]["S1"]["outcome"], "intermittent"
        )

        unstable = witnessed_earlier("unstable-baseline")
        unstable["baseline"][-1].update(status="FAIL", exit_code=1)
        unstable.update(error="Baseline failed", mutant=[])
        result = self.record("result", result=unstable)["scenarios"]["S1"]
        self.assertEqual(result["outcome"], "open")
        self.assertIn("unstable", result["reason"])

    @pytest.mark.level("integration")
    def test_approved_exact_test_and_mocked_path_have_distinct_false_dispositions(self) -> None:
        s2 = scenario("S2", "threshold", "900", "1000")
        evidence = {
            "tool_id": "threshold-unit",
            "stage_id": "threshold-unit",
            "test": "threshold-unit",
            "exact_assertion": "threshold-unit assertion",
            "expected": "900",
            "expectation_source": s2["expectation_source"],
            "exercises_target": True,
            "independent_expectation": True,
            "mocked_target": False,
        }
        state = self.prepare(
            [s2, {**s2, "id": "S3"}],
            {
                "S2": answer(
                    0.0,
                    disposition={
                        "kind": "direct",
                        "reason": "Exact assertion",
                        "evidence": evidence,
                    },
                ),
                "S3": answer(
                    0.0,
                    disposition={
                        "kind": "direct",
                        "reason": "Wrapper assertion",
                        "evidence": {**evidence, "mocked_target": True},
                    },
                ),
            },
        )
        self.assertEqual(state["batch"]["approved"], [])
        self.assertEqual(state["scenarios"]["S2"]["outcome"], "sufficient")
        self.assertEqual(state["open"], ["S3"])
        self.assertFalse(state["active"])

    @pytest.mark.level("integration")
    def test_out_of_scope_patch_and_candidate_drift_preserve_source(self) -> None:
        s1 = scenario("S1", "balance", "100", "200")
        state = self.prepare([s1], {"S1": answer(1.0)})
        dispatch = state["batch"]["author"]["dispatch"]
        self.submit("bind", dispatch=dispatch, session=self.author())
        patch = fault(INSERT, DOUBLE)
        before = mutations.status(self.process, self.manifest)
        with self.assertRaisesRegex(ValueError, "paths or digest"):
            self.submit(
                "patches",
                dispatch=dispatch,
                handle="author-session",
                patches={"S1": {**patch, "paths": ["checks.py"]}},
            )
        self.assertEqual(before, mutations.status(self.process, self.manifest))
        self.product.write_text(self.candidate + "# drift\n")
        self.submit("patches", dispatch=dispatch, handle="author-session", patches={"S1": patch})
        result = self.execute("S1", self.claim("S1"))
        self.assertIn("candidate drifted", result["error"])
        self.assertEqual(self.record("result", result=result)["open"], ["S1"])
        self.assertTrue(self.product.read_text().endswith("# drift\n"))
