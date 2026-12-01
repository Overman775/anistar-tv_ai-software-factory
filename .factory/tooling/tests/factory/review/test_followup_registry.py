"""Freeze optional named follow-up tests without making them a Review entry gate."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from factory.paths import FACTORY_ROOT
from factory.project.profile_rules import registered_check as implement_check
from factory.project.profile_rules import validate
from factory.review import command_execution, review_run, subject
from factory.review.command_plan import command_inputs, receipt_errors, scenario_is_covered
from factory.review.protocol.contracts import canonical_scope_hash, validate_manifest, wire_identity
from factory.review.protocol.plan import prepare, validate_plan
from tests.factory.review.cycle_fixture import ReviewCycleFixture
from tests.factory.review.fixture_protocol import write_json
from tests.factory.review.test_review_cycle import assess, lens_results

CASE = "PlayerTests.test_late_response_after_exit"
SCRIPT = """\
import json
import sys
import unittest
from pathlib import Path

def record(history, active, response):
    if active:
        history.append(response)

class PlayerTests(unittest.TestCase):
    def test_ordinary_exit(self):
        history = []
        record(history, True, 'first response')
        self.assertEqual(history, ['first response'])

    def test_late_response_after_exit(self):
        history = []
        record(history, False, 'late response')
        self.assertEqual(history, [])

suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1], sys.modules[__name__])
tests = [test.id().removeprefix('__main__.') for test in suite]
result = unittest.TextTestRunner(stream=sys.stderr).run(suite)
with Path(sys.argv[2]).open('a', encoding='utf-8') as stream:
    stream.write(json.dumps(tests) + '\\n')
print('FACTORY_TEST_SELECTION ' + json.dumps({
    'mode': 'filtered',
    'selected': len(tests),
    'completed': result.testsRun,
    'tests': tests,
    'files': ['check_player.py'],
}))
sys.exit(0 if result.wasSuccessful() else 1)
"""


def profile(log: Path) -> dict[str, Any]:
    late = {
        "id": "late-response",
        "level": "slice",
        "kind": "tests",
        "method": "Execute late response after player exit",
        "for": {"paths_any": ["lib/**"]},
        "execution": {
            "argv": [sys.executable, "-B", "check_player.py", CASE, str(log)],
            "cwd": ".",
            "timeout_seconds": 20,
            "mode": "filtered",
            "selection_files": True,
            "inputs": ["check_player.py"],
        },
    }
    inactive = deepcopy(late)
    inactive.update(id="other-feature", **{"for": {"paths_any": ["other/**"]}})
    return {
        "id": "review-followup-fixture",
        "gates": [
            {
                "id": "review-followup",
                "at": ["code-review.followup"],
                "checks": [late, inactive],
            }
        ],
    }


class FollowupRegistryTests(unittest.TestCase):
    def fixture(self) -> tuple[ReviewCycleFixture, dict[str, Any], Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        outside = Path(temporary.name).resolve()
        root = outside / "project"
        config = root / ".factory/project/project.yaml"
        config.parent.mkdir(parents=True)
        log = outside / "selected.jsonl"
        config.write_text(yaml.safe_dump(profile(log)), encoding="utf-8")
        (root / "AGENTS.md").write_text("Accepted Review fixture policy.\n", encoding="utf-8")
        (root / "check_player.py").write_text(SCRIPT, encoding="utf-8")
        fixture = ReviewCycleFixture(
            root,
            baseline_paths=["AGENTS.md", "check_player.py", config.relative_to(root).as_posix()],
        )
        request = {
            "mode": "local",
            "target": "Identify evidence for late replies after exiting the player",
            "base_sha": fixture.base_sha,
            "scope_files": fixture.scope,
            "context": {
                "sources": [],
                "requirements": [],
                "limitations": ["Receipt fixture"],
                "pr": None,
            },
            "command_selection_reason": "Review follows accepted project check applicability.",
        }
        return fixture, request, log

    def test_registered_named_check_executes_once_without_joining_mandatory_plan(self) -> None:
        fixture, request, log = self.fixture()
        git = fixture.git_read_only() if os.name == "posix" else nullcontext()
        with git, chdir(fixture.root):
            opened = review_run.initialize_request(request, "followup-registry-fixture")
            run = review_run.record(opened["run_id"])
            manifest = run.subject["manifest"]
            self.assertEqual([], manifest["checks"])
            self.assertEqual(["late-response"], [row["id"] for row in manifest["followup_checks"]])
            self.assertEqual(["check_player.py"], command_inputs(manifest, "late-response"))
            self.assertEqual([], validate_manifest(manifest))
            with self.assertRaisesRegex(ValueError, "Unknown check"):
                review_run.check(opened["run_id"], "late-response", "not-mandatory")
            self.assertFalse(log.exists())

            key, request_id = "late-response", "followup:late-response-after-exit"
            with command_execution.project_checks(
                fixture.root, manifest, key, request_id
            ) as marker:
                receipt = command_execution.run_check(
                    fixture.root,
                    manifest,
                    key,
                    request_id,
                    marker=marker,
                    revision=run.subject["tool_revision"],
                )
                duplicate = command_execution.run_check(
                    fixture.root,
                    manifest,
                    key,
                    request_id,
                    marker=marker,
                    revision=run.subject["tool_revision"],
                )

            self.assertEqual(receipt, duplicate)
            self.assertEqual([], receipt_errors(manifest, receipt))
            self.assertEqual("PASS", receipt["status"])
            self.assertEqual(manifest["snapshot_id"], receipt["snapshot_id"])
            self.assertEqual(
                {
                    "mode": "filtered",
                    "selected": 1,
                    "completed": 1,
                    "tests": [CASE],
                    "files": ["check_player.py"],
                },
                receipt["stages"][0]["selection"],
            )
            self.assertTrue(scenario_is_covered(receipt, key, CASE))
            self.assertFalse(scenario_is_covered(receipt, key, "PlayerTests.test_ordinary_exit"))
            self.assertEqual(
                [[CASE]],
                [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()],
            )

    def test_bound_tester_publishes_one_receipt_for_the_open_question(self) -> None:
        fixture, request, log = self.fixture()
        request["context"] = {
            "sources": [
                {
                    "id": "order",
                    "locator": "fixture:player",
                    "content": "An exited player ignores late callbacks.",
                    "captured_at": "fixture",
                }
            ],
            "requirements": [
                {
                    "id": "C-LATE",
                    "source_id": "order",
                    "text": "An exited player ignores a late callback.",
                }
            ],
            "limitations": [],
            "pr": None,
        }
        request["additional_checks"] = [
            {
                "id": "ordinary-exit",
                "kind": "tests",
                "method": "Check the neighboring ordinary-exit scenario.",
                "execution": {
                    "argv": [
                        sys.executable,
                        "-B",
                        "check_player.py",
                        "PlayerTests.test_ordinary_exit",
                        str(log),
                    ],
                    "cwd": ".",
                    "mode": "filtered",
                    "timeout_seconds": 20,
                    "inputs": ["check_player.py"],
                },
            }
        ]
        output = log.parent / "result.json"
        parser = review_run.build_parser()
        with chdir(fixture.root):
            opened = review_run.initialize_request(request, "targeted-player-registry")
            run_id = opened["run_id"]

            def call(action: str, *args: str) -> dict[str, Any]:
                return review_run.operate(parser.parse_args([action, "--run", run_id, *args]))

            ordinary = call("check", "--id", "ordinary-exit", "--request", "full")
            self.assertEqual(ordinary["status"], "PASS")
            assess(call, output)
            main = call("assignment", "--id", "reviewer-main")
            main_ticket = (
                "--id",
                "reviewer-main",
                "--dispatch",
                main["dispatch"],
                "--handle",
                "main",
            )
            call("bind", *main_ticket)
            write_json(output, lens_results(call("packet", *main_ticket), fixture.deleted_path))
            call("submit", *main_ticket, "--input", str(output))

            claim = {
                "kind": "tool",
                "tool_id": "ordinary-exit",
                "command_index": 0,
            }
            question = {
                "id": "callback",
                "criterion_id": "C-LATE",
                "question": "Does an exited player ignore late callbacks?",
                "expected_evidence": "A late callback leaves the exited player untouched.",
                "method": "direct",
                "evidence": [claim],
                "critical": False,
                "test_subject": {
                    "check_id": "ordinary-exit",
                    "stage_id": "ordinary-exit",
                    "test": CASE,
                    "followup_check_id": "late-response",
                },
            }
            assessment = {
                "question_id": "callback",
                "criterion_id": "C-LATE",
                "status": "open",
                "need": "execution",
                "reason": "The ordinary-exit test does not exercise a later callback.",
                "evidence": [claim],
            }
            write_json(output, {"question": question, "assessment": assessment})
            action = call("question", "--input", str(output), "--request", "ask")
            self.assertEqual(action["action"], "tester")
            manifest = review_run.record(run_id).subject["manifest"]
            qa = {**wire_identity(manifest), "code_verdict": "APPROVE"}
            write_json(output, qa)
            first = call("finish", "--input", str(output), "--request", "before-tester")
            self.assertEqual(first["pipeline_status"], "INCOMPLETE")

            tester = call("assignment", "--id", action["assignment"])
            ticket = (
                "--id",
                action["assignment"],
                "--dispatch",
                tester["dispatch"],
                "--handle",
                "tester",
            )
            call("bind", *ticket)
            receipt = call("followup-check", *ticket, "--request", "first-delivery")
            self.assertEqual(
                receipt, call("followup-check", *ticket, "--request", "second-delivery")
            )
            self.assertEqual(receipt["snapshot_id"], opened["snapshot_id"])
            self.assertEqual(receipt["status"], "PASS")
            self.assertEqual(receipt["stages"][0]["selection"]["tests"], [CASE])

            write_json(
                output,
                {
                    "question_id": "callback",
                    "criterion_id": "C-LATE",
                    "status": "established",
                    "reason": "The named callback test observed the retained exited state.",
                    "evidence": [{"kind": "tool", "tool_id": "late-response", "command_index": 0}],
                },
            )
            call("submit", *ticket, "--input", str(output), "--request", "evidence")
            write_json(output, qa)
            result = call("finish", "--input", str(output), "--request", "after-tester")
            self.assertEqual(result["pipeline_status"], "COMPLETE")
            self.assertEqual(result["followup_check_receipts"], {"callback": receipt})
            self.assertEqual(call("report", "--version", "1")["reference"], first["report_ref"])
            self.assertEqual(result["report_ref"]["version"], 2)
            self.assertEqual(
                [["PlayerTests.test_ordinary_exit"], [CASE]],
                [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()],
            )

    def test_followup_definition_and_inputs_are_bound_at_intake(self) -> None:
        fixture, request, log = self.fixture()
        with chdir(fixture.root):
            captured = subject.capture(
                {**request, "review_id": "followup-registry-fixture"}, FACTORY_ROOT
            )
            manifest = captured["manifest"]
            substituted = deepcopy(manifest)
            substituted["followup_checks"][0]["execution"]["argv"][-2] = (
                "PlayerTests.test_ordinary_exit"
            )
            self.assertNotEqual(manifest["scope_hash"], canonical_scope_hash(substituted))
            substituted["scope_hash"] = canonical_scope_hash(substituted)
            with self.assertRaisesRegex(ValueError, "missing/changed registered Review follow-up"):
                validate_plan(substituted)

            external = deepcopy(manifest)
            external["additional_checks"] = [
                {
                    "id": "other-feature",
                    "method": "Attempt follow-up ID substitution",
                    "execution": {"argv": [sys.executable, "-c", "pass"]},
                }
            ]
            with self.assertRaisesRegex(
                ValueError, "cannot reuse a registered Review follow-up ID"
            ):
                prepare(external)
            with self.assertRaisesRegex(ValueError, "belongs to Review"):
                implement_check(validate(profile(log)), "late-response", fixture.scope)
            (fixture.root / "check_player.py").write_text(
                "print('replacement')\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "source drift"):
                subject.fresh(captured)
        self.assertFalse(log.exists())

    def test_followup_gate_rejects_broad_and_effectful_declarations(self) -> None:
        for case in ("kind", "full", "decision", "after", "composite", "output", "mixed"):
            with self.subTest(case=case):
                raw = profile(Path("unused.jsonl"))
                gate = raw["gates"][0]
                entry = gate["checks"][0]
                execution = entry["execution"]
                if case == "kind":
                    entry["kind"] = "build"
                elif case == "full":
                    execution["mode"] = "full"
                elif case == "decision":
                    entry["decision"] = "example"
                elif case == "after":
                    entry["after"] = ["other-feature"]
                elif case == "composite":
                    execution.update(argv=[], stages=["other-feature"])
                    del execution["selection_files"]
                elif case == "output":
                    execution["outputs"] = ["generated.txt"]
                else:
                    gate["at"].append("implement.verify")
                with self.assertRaisesRegex(ValueError, "Review follow-up"):
                    validate(raw)
