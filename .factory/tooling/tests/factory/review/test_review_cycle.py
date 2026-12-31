"""Exercise local Review intake and receipts on the public launcher."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import chdir, closing, nullcontext
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from bootstrap import clean_environment
from factory.database.provider import current_database
from factory.processes.records import ProcessRun
from factory.review import command_execution, cycle_runtime, review_run
from factory.review.protocol import submission
from factory.review.protocol.contracts import PacketSchema, wire_identity
from factory.review.protocol.evidence import EVIDENCE
from factory.review.report_versions import versioned_report
from factory.review.run_tool_checks import run_command
from factory.runtime import final_review, verifier
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.review.cycle_fixture import ReviewCommandProbe, ReviewCycleFixture
from tests.factory.review.fixture_protocol import source_evidence, write_json
from tests.factory.runtime.workflow_fixture import REPORT_FULL_TEST, WorkflowFixture


def assessment_for(route: dict[str, Any]) -> dict[str, Any]:
    return {
        "revision": route["route"]["revision"],
        "answers": {
            "review-product-impact": {
                "choice": "minor",
                "probabilities": {"minor": 0.9, "material": 0.09, "critical": 0.01},
                "confidence": 0.95,
                "source": "fixture:label",
                "reason": "Only copy and its receipt changed",
            },
            "review-verification-scope": {
                "choice": "direct",
                "probabilities": {"direct": 0.9, "trace": 0.09, "cross-check": 0.01},
                "confidence": 0.95,
                "source": "fixture:request",
                "reason": "Compare direct receipt with accepted text",
            },
        },
    }


def assess(call: Callable[..., dict[str, Any]], output: Path) -> None:
    write_json(output, assessment_for(call("decision-packet")))
    call("decision-submit", "--input", str(output), "--request", "submit-route")


def lens_results(packet: dict[str, Any], deleted_path: str) -> dict[str, Any]:
    return {
        "reports": [
            {
                **wire_identity(packet),
                "lens": direction,
                "done_signal": "COMPLETE",
                "findings": [],
                "gates": [
                    {
                        "gate_id": key,
                        "status": "PASS",
                        "evidence": [source_evidence(deleted_path, side="old")],
                    }
                    for key in gates
                ],
            }
            for direction, gates in packet["directions"].items()
        ]
    }


class LocalReviewTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_managed_submission_schemas_bind_nested_contracts_and_test_context(self) -> None:
        main = submission.main_schema([3, 7], questions=True)
        context = main["properties"]["test_context"]
        self.assertEqual(["3", "7"], context["required"])
        self.assertEqual(
            ["explained", "unclear"],
            context["properties"]["3"]["properties"]["relation"]["enum"],
        )
        self.assertIn("test_context", main["required"])
        self.assertNotIn("test_context", submission.main_schema([], questions=False)["properties"])
        self.assertNotIn("questions", submission.main_schema([], questions=False)["properties"])

        def check_refs(value: Any, definitions: dict[str, Any]) -> None:
            if isinstance(value, dict):
                if ref := value.get("$ref"):
                    self.assertTrue(ref.startswith("#/$defs/"))
                    self.assertIn(ref.removeprefix("#/$defs/"), definitions)
                for child in value.values():
                    check_refs(child, definitions)
            elif isinstance(value, list):
                for child in value:
                    check_refs(child, definitions)

        qa = submission.qa_schema()
        self.assertNotIn("QA", main["$defs"])
        self.assertNotIn("LensResult", qa["$defs"])
        for schema in (main, qa):
            check_refs(schema, schema["$defs"])
            defs = schema["$defs"]
            self.assertNotIn("title", defs["SourceEvidence"]["properties"]["path"])
            evidence = EVIDENCE.json_schema(schema_generator=PacketSchema)
            for name, body in evidence.pop("$defs").items():
                self.assertEqual(body, defs[name])
            self.assertEqual(evidence, defs["Evidence"])
            owners = (
                ("EvidenceQuestion", "QuestionAnswer", "Finding", "LensGate")
                if schema is main
                else ("BehaviorEffect", "Dismissal", "FindingResolution", "Finding")
            )
            for name in owners:
                field = defs[name]["properties"]["evidence"]
                self.assertEqual({"$ref": "#/$defs/Evidence"}, field["items"], name)
        self.assertEqual(
            {"$ref": "#/$defs/Evidence"},
            main["$defs"]["IndependentEvidence"]["properties"]["source"],
        )

    @pytest.mark.level("integration")
    @unittest.skipUnless(
        sys.platform in {"linux", "darwin"} and os.geteuid() != 0,
        "Requires an unprivileged protected Unix socket",
    )
    def test_managed_decision_rejection_through_worker_clients(self) -> None:
        from factory.isolated_runs.linux_supervisor import ReviewToolBinding, _pilot_mcp_request
        from factory.isolated_runs.macos_worker import _mcp_tool_request, _mcp_tool_result
        from factory.runtime.implement_runtime import (
            AttemptAddress,
            submit_worker_review,
            worker_report_ingress,
        )
        from factory.runtime.workflow import Ledger

        with tempfile.TemporaryDirectory(prefix="of-") as temporary:
            folder = Path(temporary).resolve()
            root = folder / "project"
            profile = root / ".factory/project/project.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text("id: managed-review-fixture\n")
            (root / "AGENTS.md").write_text("Fixture policy.\n")
            fixture = ReviewCycleFixture(
                root, baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md"]
            )
            requirement = {"id": "AC1", "source_id": "request", "text": "Record the return"}
            parent = "run-" + "a" * 12
            with chdir(root):
                review_id = review_run.initialize_request(
                    {
                        "mode": "local",
                        "target": "Local receipt history",
                        "base_sha": fixture.base_sha,
                        "scope_files": fixture.scope,
                        "context": {
                            "sources": [
                                {
                                    "id": "request",
                                    "locator": "user:request",
                                    "content": requirement["text"],
                                    "captured_at": "fixture",
                                }
                            ],
                            "requirements": [requirement],
                            "limitations": [],
                            "pr": None,
                        },
                        "command_selection_reason": "Registered fixture check",
                        "additional_checks": [
                            {
                                "id": "tests",
                                "method": "Verify the fixture",
                                "execution": {"argv": [sys.executable, "-c", "print('checked')"]},
                            }
                        ],
                    },
                    "decision-replay",
                )["run_id"]
                job = review_run.managed_review_job(root, parent, review_id)
                assert job is not None
                self.assertEqual("managed-review-decision", job.node)
                review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
                body = assessment_for(review_run.managed_review_packet(root, job))
                body["answers"]["review-product-impact"]["probabilities"] = {
                    "minor": 0.5,
                    "material": 0.5,
                    "critical": 0.0,
                }
                operation = job.operation("prompt")
                review_run.managed_review_checkpoint(
                    root, job, "prompt", {"operation_key": operation}
                )
                ticket = {
                    "review_id": review_id,
                    "node": job.node,
                    "dispatch": job.dispatch,
                    "handle": job.handle,
                    "submission": "decision-submit",
                }
                identity = AttemptAddress(
                    parent, job.transport_node, job.dispatch, operation, job.handle, job.generation
                )
                binding = ReviewToolBinding(
                    job.review_id, job.node, job.role, job.dispatch, job.handle
                )
                channel = folder / "r"

                def mac(value: dict[str, Any]) -> object:
                    request = _mcp_tool_request(
                        {"action": "submit_review", "value": value},
                        job.transport_node,
                        job.dispatch,
                        ticket,
                    )
                    result = _mcp_tool_result(str(channel), request)
                    content: Any = result["content"]
                    text: str = content[0]["text"]
                    if result.get("isError"):
                        raise ValueError(text)
                    return json.loads(text)

                def linux(value: dict[str, Any]) -> object:
                    return _pilot_mcp_request(
                        str(channel),
                        job.transport_node,
                        job.dispatch,
                        {"action": "submit_review", "value": value},
                        review=binding,
                    )

                def cli(value: dict[str, Any]) -> object:
                    return submit_worker_review(channel, {**ticket, "value": value})

                with worker_report_ingress(
                    Ledger(root),
                    identity,
                    channel,
                    worker_uid=os.geteuid(),
                    worker_gid=os.getegid(),
                    review_delivery=partial(review_run.managed_review_reply, root, job),
                    local=True,
                ):
                    bad = {
                        **body,
                        "review_id": review_id,
                        "snapshot_id": job.snapshot_id,
                        "findings": [],
                        "summary": "INCIDENT-PRIVATE",
                    }
                    initial = deepcopy(review_run.record(review_id).state.facts)
                    incomplete = deepcopy(body)
                    del incomplete["answers"]["review-product-impact"]["reason"]
                    bad_distribution = deepcopy(body)
                    bad_distribution["answers"]["review-product-impact"]["probabilities"][
                        "minor"
                    ] = 0.6
                    stale = {**body, "revision": body["revision"] + 1}
                    partial_reply = deepcopy(body)
                    del partial_reply["answers"]["review-product-impact"]
                    for invalid in (incomplete, bad_distribution, stale, partial_reply):
                        with self.assertRaises(ValueError):
                            mac(invalid)
                        self.assertFalse(
                            any(
                                "managed_reply" in row
                                for row in review_run.managed_review_state(root, job).evidence
                            )
                        )
                        self.assertEqual(initial, review_run.record(review_id).state.facts)
                    for client in (mac, linux, cli):
                        with self.assertRaises(ValueError) as error:
                            client(bad)
                        message = str(error.exception)
                        self.assertLess(len(message), 500)
                        for term in ("decision", "submission_schema", "resubmit", "assignment"):
                            self.assertIn(term, message.lower())
                        for secret in ("INCIDENT-PRIVATE", review_id, job.snapshot_id):
                            self.assertNotIn(secret, message)
                        attempt = review_run.managed_review_state(root, job)
                        self.assertEqual("running", attempt.status)
                        self.assertFalse(any("managed_reply" in row for row in attempt.evidence))
                        self.assertEqual(initial, review_run.record(review_id).state.facts)
                    with self.assertRaises(ValueError) as error:
                        submit_worker_review(
                            channel, {**ticket, "dispatch": "f" * 32, "value": body}
                        )
                    self.assertNotIn("submission_schema", str(error.exception))
                    saved = mac(body)
                    self.assertEqual(saved, linux(body))
                    self.assertEqual(saved, cli(body))
                    self.assertNotIn("review_decisions", review_run.record(review_id).state.facts)
                    with self.assertRaises(ValueError):
                        review_run.managed_review_checkpoint(
                            root, job, "sealed", {"operation_key": operation}
                        )
                    proof = {"proof_id": "c" * 64, "operation_key": operation}
                    sealed = review_run.managed_review_checkpoint(root, job, "sealed", proof)
                    self.assertEqual(
                        sealed, review_run.managed_review_checkpoint(root, job, "sealed", proof)
                    )
                    history = review_run.record(review_id).state.facts["review_decisions"]
                    self.assertEqual([body], history["rounds"][-1]["submissions"])
                    current = history["rounds"][-1]
                    self.assertIn("review-product-impact", current["unresolved"])
                    self.assertEqual(
                        "direct", current["accepted"]["review-verification-scope"]["value"]
                    )

    @pytest.mark.level("integration")
    def test_managed_review_replays_bound_lifecycle_and_publishes_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            root = folder / "project"
            profile = root / ".factory/project/project.yaml"
            profile.parent.mkdir(parents=True)
            scenario = "ReviewTests.test_history"
            code = """
import json, sys, unittest
class ReviewTests(unittest.TestCase):
    def test_history(self):
        self.assertEqual(["open", "closed"][-1], "closed")
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1], sys.modules["__main__"])
result = unittest.TextTestRunner().run(suite)
print("FACTORY_TEST_SELECTION " + json.dumps({
    "mode": "filtered", "selected": 1, "completed": result.testsRun,
    "tests": [sys.argv[1]], "skipped_tests": [],
}))
sys.exit(not result.wasSuccessful())
"""
            profile.write_text(
                yaml.safe_dump(
                    {
                        "id": "managed-review-fixture",
                        "gates": [
                            {
                                "id": "review-extra",
                                "at": ["code-review.followup"],
                                "checks": [
                                    {
                                        "id": "history-check",
                                        "kind": "tests",
                                        "level": "slice",
                                        "method": "Run the named history case",
                                        "execution": {
                                            "argv": [sys.executable, "-c", code, scenario],
                                            "cwd": ".",
                                            "timeout_seconds": 20,
                                            "mode": "filtered",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
            fixture = ReviewCycleFixture(
                root, baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md"]
            )
            parent = "run-" + "a" * 12
            requirement = {"id": "AC1", "source_id": "request", "text": "Record the return"}
            with (
                chdir(root),
                patch.object(command_execution, "run_command", wraps=run_command) as physical,
            ):
                opened = review_run.initialize_request(
                    {
                        "mode": "local",
                        "target": "Local receipt history",
                        "base_sha": fixture.base_sha,
                        "scope_files": fixture.scope,
                        "context": {
                            "sources": [
                                {
                                    "id": "request",
                                    "locator": "user:request",
                                    "content": requirement["text"],
                                    "captured_at": "fixture",
                                }
                            ],
                            "requirements": [requirement],
                            "limitations": [],
                            "pr": None,
                        },
                        "command_selection_reason": "Registered fixture check",
                        "additional_checks": [
                            {
                                "id": "tests",
                                "method": "Verify the fixture",
                                "execution": {"argv": [sys.executable, "-c", "print('checked')"]},
                            }
                        ],
                    },
                    "managed-review-fixture",
                )
                review_id = opened["run_id"]
                manifest = review_run.record(review_id).subject["manifest"]
                handles: set[str] = set()

                for node, role, submission in (
                    ("managed-review-decision", "judge", "decision-submit"),
                    ("reviewer-main", "reviewer", "submit"),
                    ("reviewer-targeted:history", "reviewer", "submit"),
                    ("managed-review-qa", "judge", "finish"),
                ):
                    job = review_run.managed_review_job(root, parent, review_id)
                    assert job is not None
                    self.assertEqual((node, role), (job.node, job.role))
                    self.assertEqual(manifest["snapshot_id"], job.snapshot_id)
                    self.assertNotIn(job.handle, handles)
                    handles.add(job.handle)
                    self.assertEqual(job, review_run.managed_review_job(root, parent, review_id))
                    review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
                    packet = review_run.managed_review_packet(root, job)
                    if submission == "decision-submit":
                        self.assertFalse(packet["submission_schema"]["additionalProperties"])
                        self.assertNotIn(
                            "title", packet["submission_schema"]["properties"]["revision"]
                        )
                        self.assertFalse(
                            packet["submission_schema"]["properties"]["answers"][
                                "additionalProperties"
                            ]["additionalProperties"]
                        )
                        self.assertIn("resubmit", packet["submission_instructions"])
                        body = assessment_for(packet)
                    elif node == "reviewer-main":
                        self.assertEqual(packet["check_receipts"]["tests"]["status"], "PASS")
                        self.assertNotIn("evidence_schema", packet)
                        self.assertIn(
                            "submission_schema.$defs.Evidence", packet["evidence_instructions"]
                        )
                        followup = packet["registered_followup_questions"]
                        self.assertNotIn("question_schema", followup)
                        self.assertNotIn("assessment_schema", followup)
                        schema = packet["submission_schema"]
                        source_schema = schema["$defs"]["SourceEvidence"]
                        self.assertFalse(source_schema["additionalProperties"])
                        self.assertNotIn("snapshot_id", source_schema["properties"])
                        self.assertEqual({"reports", "questions"}, set(schema["properties"]))
                        self.assertEqual(
                            {
                                "question": {"$ref": "#/$defs/EvidenceQuestion"},
                                "assessment": {"$ref": "#/$defs/QuestionAnswer"},
                            },
                            schema["properties"]["questions"]["items"]["properties"],
                        )
                        self.assertNotIn("test_reading", packet)
                        instructions = packet["submission_instructions"]
                        for phrase in (
                            "finding on a changed text line, including SYS-INTENT",
                            "omit kind",
                            "path and line matching the verified source evidence",
                            "genuinely absent implementation",
                            "kind: missing-requirement, null path and line",
                            "documented investigation",
                            "evidence of the requirement and investigation",
                        ):
                            self.assertIn(phrase, instructions)
                        defs = schema["$defs"]
                        self.assertEqual(
                            {"$ref": "#/$defs/LensResult"},
                            schema["properties"]["reports"]["items"],
                        )
                        self.assertEqual(
                            {"$ref": "#/$defs/LensGate"},
                            defs["LensResult"]["properties"]["gates"]["items"],
                        )
                        self.assertEqual(
                            {"$ref": "#/$defs/Finding"},
                            defs["LensResult"]["properties"]["findings"]["items"],
                        )
                        for name in ("Finding", "LensGate"):
                            self.assertEqual(
                                {"$ref": "#/$defs/Evidence"},
                                defs[name]["properties"]["evidence"]["items"],
                            )
                        self.assertIn("snapshot_id", defs["LensResult"]["properties"])
                        body = lens_results(packet, fixture.deleted_path)
                        self.assertEqual(
                            ["history-check"],
                            [
                                check["id"]
                                for check in packet["registered_followup_questions"]["checks"]
                            ],
                        )
                        body["questions"] = [
                            {
                                "question": {
                                    "id": "history",
                                    "criterion_id": "AC1",
                                    "question": "Does the final history entry close the request?",
                                    "expected_evidence": "The named history assertion completed.",
                                    "method": "direct",
                                    "critical": False,
                                    "evidence": [],
                                    "test_subject": {
                                        "check_id": "tests",
                                        "stage_id": "tests",
                                        "test": scenario,
                                        "followup_check_id": "history-check",
                                    },
                                },
                                "assessment": {
                                    "question_id": "history",
                                    "criterion_id": "AC1",
                                    "status": "open",
                                    "reason": "The mandatory check did not exercise history closure.",
                                    "need": "execution",
                                    "evidence": [],
                                },
                            }
                        ]
                    elif node == "reviewer-targeted:history":
                        self.assertNotIn("title", packet["answer_schema"]["properties"]["reason"])
                        self.assertEqual("isolated", packet["session"]["mode"])
                        receipt = packet["followup_check_receipt"]
                        self.assertEqual("PASS", receipt["status"])
                        self.assertEqual([scenario], receipt["stages"][0]["selection"]["tests"])
                        self.assertEqual(2, physical.call_count)
                        body = {
                            "question_id": "history",
                            "criterion_id": "AC1",
                            "status": "established",
                            "reason": "The actual assertion completed.",
                            "evidence": [
                                {"kind": "tool", "tool_id": "history-check", "command_index": 0}
                            ],
                        }
                    else:
                        schema = packet["submission_schema"]
                        self.assertIn("code_verdict", schema["properties"])
                        self.assertNotIn("title", schema["properties"]["code_verdict"])
                        self.assertIn("snapshot_id", schema["properties"])
                        self.assertNotIn("answers", schema["properties"])
                        self.assertIn("route", packet)
                        self.assertIn("definitions", packet)
                        self.assertIn("code_verdict", packet["submission_instructions"])
                        identity = wire_identity(manifest)
                        self.assertEqual(identity, {key: packet[key] for key in identity})
                        body = {**identity, "code_verdict": "APPROVE"}
                    reply = {
                        "action": "review-submit",
                        "review_id": review_id,
                        "node": job.node,
                        "dispatch": job.dispatch,
                        "handle": job.handle,
                        "submission": submission,
                        "value": body,
                    }
                    with self.assertRaisesRegex(ValueError, "before the bound prompt"):
                        review_run.managed_review_reply(root, job, reply)
                    review_run.managed_review_checkpoint(
                        root, job, "prompt", {"operation_key": job.operation("prompt")}
                    )
                    with self.assertRaisesRegex(ValueError, "role or ticket"):
                        review_run.managed_review_reply(root, job, {**reply, "dispatch": "f" * 32})
                    if node == "managed-review-decision":
                        initial = deepcopy(review_run.record(review_id).state.facts)
                        for invalid_body in (
                            {
                                **body,
                                "review_id": "PRIVATE",
                                "snapshot_id": "PRIVATE",
                                "findings": [],
                                "summary": "PRIVATE",
                            },
                            {**body, "revision": body["revision"] + 1},
                            {**body, "answers": {"review-product-impact": {"choice": "PRIVATE"}}},
                        ):
                            with self.assertRaises(ValueError) as error:
                                review_run.managed_review_reply(
                                    root, job, {**reply, "value": invalid_body}
                                )
                            self.assertIn("submission_schema", str(error.exception))
                            self.assertNotIn("PRIVATE", str(error.exception))
                            attempt = review_run.managed_review_state(root, job)
                            self.assertEqual("running", attempt.status)
                            self.assertFalse(
                                any("managed_reply" in row for row in attempt.evidence)
                            )
                            self.assertEqual(initial, review_run.record(review_id).state.facts)
                    if node in {"reviewer-main", "managed-review-qa"}:
                        initial = deepcopy(review_run.record(review_id).state.facts)
                        for invalid_body in ({**body, "unexpected": True}, assessment_for(packet)):
                            with self.assertRaises(ValueError):
                                review_run.managed_review_reply(
                                    root, job, {**reply, "value": invalid_body}
                                )
                            attempt = review_run.managed_review_state(root, job)
                            self.assertEqual("running", attempt.status)
                            self.assertFalse(
                                any("managed_reply" in row for row in attempt.evidence)
                            )
                            self.assertEqual(initial, review_run.record(review_id).state.facts)
                    if node == "reviewer-main":
                        invalid = deepcopy(reply)
                        invalid["value"]["reports"][0]["gates"][0]["evidence"][0]["snapshot_id"] = (
                            manifest["snapshot_id"]
                        )
                        with self.assertRaisesRegex(ValueError, "Invalid managed Review evidence"):
                            review_run.managed_review_reply(root, job, invalid)
                        attempt = review_run.managed_review_state(root, job)
                        self.assertEqual("running", attempt.status)
                        self.assertFalse(any("managed_reply" in row for row in attempt.evidence))
                    if node == "reviewer-targeted:history":
                        invalid = {**reply, "value": {**body, "question_id": "unrelated"}}
                        with self.assertRaisesRegex(ValueError, "Invalid managed Review reply"):
                            review_run.managed_review_reply(root, job, invalid)
                    saved = review_run.managed_review_reply(root, job, reply)
                    self.assertEqual(saved, review_run.managed_review_reply(root, job, reply))
                    if node == "managed-review-decision":
                        self.assertNotIn(
                            "review_decisions", review_run.record(review_id).state.facts
                        )
                    self.assertIsNone(review_run.record(review_id).state.terminal)
                    proof = {"proof_id": "c" * 64, "operation_key": job.operation("prompt")}
                    with self.assertRaisesRegex(ValueError, "cessation is unproved"):
                        review_run.managed_review_checkpoint(
                            root, job, "sealed", {**proof, "operation_key": "d" * 64}
                        )
                    applied = review_run.managed_review_checkpoint(root, job, "sealed", proof)
                    self.assertEqual(
                        applied, review_run.managed_review_checkpoint(root, job, "sealed", proof)
                    )
                    self.assertEqual(saved, review_run.managed_review_reply(root, job, reply))
                    if node == "managed-review-decision":
                        history = review_run.record(review_id).state.facts["review_decisions"]
                        self.assertEqual([body], history["rounds"][-1]["submissions"])
                self.assertIsNone(review_run.managed_review_job(root, parent, review_id))
                run = review_run.record(review_id)
                self.assertEqual("completed", run.state.terminal)
                self.assertEqual(1, len(run.state.facts["final"]))
                ref, report = versioned_report(run)
                self.assertEqual(manifest["snapshot_id"], ref["snapshot_id"])
                self.assertEqual("APPROVE", report["code_verdict"])
                self.assertEqual(2, physical.call_count)
                self.assertEqual(1, len(run.state.facts["followup_receipts"]))
                self.assertEqual("closed", cycle_runtime.plan_questions(run, manifest)[0]["action"])

    @pytest.mark.level("integration")
    def test_disabled_reaches_verifier_with_evidence_gap_and_no_review(self) -> None:
        workflow = WorkflowFixture(self.addCleanup, programmatic=True)
        workflow.enable_verifier()
        workflow.config["implement"] = {"review_launch": "disabled"}
        workflow.init()
        workflow.start("write-label")
        (workflow.root / "lib/example.dart").write_text("changed", encoding="utf-8")
        workflow.ledger.finish("write-label", workflow.report("write-label"))
        self.assertEqual("PASS", workflow.verify()["outcome"])
        workflow.start("verifier-label")
        packet = workflow.ledger.packet("verifier-label")
        self.assertNotIn("review_report", packet)
        self.assertEqual("done", workflow.ledger.read()["nodes"]["verify-label"]["status"])
        question = "User-facing action still needs evidence"
        accepted = {
            "source": packet["verifier_requirements"]["task-goal"]["source"],
            "status": "risk_accepted",
            "observation": "Owner accepted the risk of the observation remaining open.",
            "evidence": ["owner-message:42"],
        }
        other = {
            key: {
                "source": req["source"],
                "status": "confirmed",
                "observation": "The inspected label matches the requirement.",
                "evidence": ["lib/example.dart:1"],
            }
            for key, req in packet["verifier_requirements"].items()
        }
        with self.assertRaisesRegex(ValueError, "recorded owner decision"):
            workflow.ledger.finish(
                "verifier-label",
                workflow.report(
                    "verifier-label", verifier_assessments={**other, "task-goal": accepted}
                ),
            )
        workflow.ledger.finish(
            "verifier-label",
            workflow.report(
                "verifier-label",
                "BLOCKED",
                stage_result="EVIDENCE_MISSING",
                verifier_assessments={
                    **other,
                    "task-goal": {
                        **accepted,
                        "status": "missing",
                        "observation": question,
                        "evidence": [],
                    },
                },
            ),
        )
        self.assertEqual(workflow.ledger.read()["nodes"]["verifier-label"]["status"], "blocked")
        self.assertFalse((workflow.root / ".factory/memory/code-review.sqlite3").exists())
        self.assertNotIn("review_bindings", workflow.ledger.read())
        answer = {
            "status": "risk_accepted",
            "question": question,
            "response": "Accept the task even though the final UI observation is open.",
            "reference": "owner-message:42",
        }
        with self.assertRaisesRegex(ValueError, "match the open Verifier question"):
            workflow.ledger.record_verifier_owner(
                "verifier-label", {"task-goal": {**answer, "question": "Unrelated question"}}
            )
        candidate = workflow.root / "lib/example.dart"
        candidate.write_text("new candidate", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Verifier candidate changed"):
            workflow.ledger.record_verifier_owner("verifier-label", {"task-goal": answer})
        candidate.write_text("changed", encoding="utf-8")
        before = workflow.ledger.read()["nodes"]["verifier-label"]["dispatch_id"]
        decisions = workflow.ledger.record_verifier_owner("verifier-label", {"task-goal": answer})
        self.assertEqual(
            workflow.ledger.record_verifier_owner("verifier-label", {"task-goal": answer}),
            decisions,
        )
        self.assertEqual(decisions["task-goal"]["dispatch_id"], before)
        workflow.start("verifier-label")
        self.assertEqual(workflow.ledger.packet("verifier-label")["verifier_owner"], decisions)
        workflow.ledger.finish(
            "verifier-label",
            workflow.report(
                "verifier-label", verifier_assessments={**other, "task-goal": accepted}
            ),
        )
        workflow.ledger.accept("accept-label")
        self.assertFalse((workflow.root / ".factory/memory/code-review.sqlite3").exists())

    @pytest.mark.level("integration")
    def test_linked_checkout_publishes_to_controlling_review_database(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            root, linked = folder / "control", folder / "linked"
            profile = root / ".factory/project/project.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text("id: linked-review\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
            case = ReviewCycleFixture(
                root, baseline_paths=["AGENTS.md", profile.relative_to(root).as_posix()]
            )
            subprocess.run(
                ["git", "worktree", "add", "--detach", str(linked), case.base_sha],
                cwd=root,
                check=True,
                capture_output=True,
            )
            (linked / case.edited_path).write_text("linked only\n", encoding="utf-8")
            request = folder / "request.json"
            write_json(
                request,
                {
                    "mode": "local",
                    "target": "Linked checkout review",
                    "scope_files": [case.edited_path],
                    "context": {
                        "sources": [],
                        "requirements": [],
                        "limitations": ["No separate requirements provided"],
                        "pr": None,
                    },
                    "command_selection_reason": "No commands are registered for the fixture",
                },
            )

            def action(cwd: Path, *args: str) -> dict[str, Any]:
                process = subprocess.run(
                    [*CLI, "review", "run", *args],
                    cwd=cwd,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                return dict(json.loads(process.stdout))

            with case.git_read_only() if os.name == "posix" else nullcontext():
                started = action(
                    linked, "init", "--run", "linked-clean-install", "--input", str(request)
                )
                history = action(root, "history", "--run", started["run_id"])
                self.assertEqual(
                    history["subject"]["manifest"]["snapshot_id"], started["snapshot_id"]
                )
            self.assertTrue((root / ".factory/memory/code-review.sqlite3").is_file())
            self.assertFalse((linked / ".factory/memory/code-review.sqlite3").exists())
            self.assertTrue(current_database().has_active_workflow(linked / ".factory"))

    @pytest.mark.level("e2e")
    def test_local_diff_reaches_command_reviewer_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            root = folder / "project"
            profile = root / ".factory/project/project.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text("id: local-review-fixture\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
            stable = root / "stable.txt"
            stable.write_text("unchanged\n", encoding="utf-8")
            fixture = ReviewCycleFixture(
                root,
                baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md", stable.name],
            )
            other_store = root / ".factory/memory/workflow.sqlite3"
            other_store.parent.mkdir(parents=True)
            other_store.write_bytes(b"outside the Review storage contract")
            checks = ReviewCommandProbe(root)
            request = folder / "request.json"
            requirement = {
                "id": "AC1",
                "source_id": "request",
                "text": "Записать возврат в историю покупателя",
            }
            write_json(
                request,
                {
                    "review_id": "ac01-local-review",
                    "mode": "local",
                    "target": "Local receipt history",
                    "base_sha": fixture.base_sha,
                    "scope_files": [*fixture.scope, stable.name],
                    "context": {
                        "sources": [
                            {
                                "id": "request",
                                "locator": "user:request",
                                "content": requirement["text"],
                                "captured_at": "fixture",
                            }
                        ],
                        "requirements": [requirement],
                        "limitations": [],
                        "pr": None,
                    },
                    "command_selection_reason": "Record the project check for the local change",
                    "additional_checks": [
                        {
                            "id": "tests",
                            "method": "recorded fixture check",
                            "execution": {"argv": checks.argv("tests")},
                        }
                    ],
                },
            )

            def action(name: str, *args: str, run: str = "ac01-local-review") -> dict[str, Any]:
                process = subprocess.run(
                    [*CLI, "review", "run", name, "--run", run, *args],
                    cwd=root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                return dict(json.loads(process.stdout))

            with fixture.git_read_only() if os.name == "posix" else nullcontext():
                started = action("init", "--input", str(request))
                manifest = action("history")["subject"]["manifest"]
                files = started["candidate_files"]
                self.assertEqual(list(files), fixture.scope)
                for path, expected in fixture.expected_files.items():
                    self.assertEqual((files[path]["old"] or {}).get("sha256"), expected.old_sha256)
                    self.assertEqual((files[path]["new"] or {}).get("sha256"), expected.new_sha256)
                receipt = action("check", "--id", "tests", "--request", "ac01-test-check")
                self.assertEqual(receipt["snapshot_id"], started["snapshot_id"])
                self.assertEqual(receipt["status"], "PASS")
                self.assertEqual(checks.runs(), ["tests"])
                output = folder / "output.json"
                assess(action, output)
                issued = action("assignment", "--id", "reviewer-main")
                worker = (
                    "--id",
                    "reviewer-main",
                    "--dispatch",
                    issued["dispatch"],
                    "--handle",
                    "main",
                )
                action("bind", *worker)
                packet = action("packet", *worker)
                self.assertEqual(packet["snapshot_id"], started["snapshot_id"])
                self.assertEqual(packet["candidate_files"], files)
                self.assertEqual(packet["context"]["requirements"], [requirement])
                self.assertIn("-legacy receipt", packet["diff"])
                self.assertIn("+return history", packet["diff"])
                write_json(output, lens_results(packet, fixture.deleted_path))
                action("submit", *worker, "--input", str(output))
                write_json(output, {**wire_identity(manifest), "code_verdict": "APPROVE"})
                report = action("finish", "--input", str(output), "--request", "ac01-qa")
                self.assertEqual(report["pipeline_status"], "COMPLETE", report["errors"])
                self.assertEqual(report["snapshot_id"], started["snapshot_id"])
                self.assertEqual(report["candidate_files"], files)
                self.assertEqual(report["schema_version"], "5")
                coverage = report["file_coverage"]
                self.assertEqual(set(coverage), set(fixture.scope))
                self.assertEqual(
                    [(row["operation"], row["status"]) for row in coverage[fixture.edited_path]],
                    [("delete_lines", "skipped"), ("add_lines", "skipped")],
                )
                self.assertEqual(coverage[fixture.deleted_path][0]["status"], "cited")
                self.assertEqual(coverage[fixture.added_path][0]["status"], "skipped")
                self.assertTrue(coverage[fixture.added_path][0]["reason"])
                readback = action("report", "--version", "1")
                self.assertEqual(readback["reference"], report["report_ref"])
                self.assertEqual(readback["result"]["source_requirements"], [requirement])
                self.assertIn(requirement["text"], readback["markdown"])
                self.assertIn("version 1", readback["markdown"])
                self.assertIn("APPROVE", readback["markdown"])
                self.assertEqual(other_store.read_bytes(), b"outside the Review storage contract")

                stable.write_text("changed inside the declared scope\n", encoding="utf-8")
                drift = subprocess.run(
                    [*CLI, "review", "run", "status", "--run", started["run_id"]],
                    cwd=root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(drift.returncode, 0)
                self.assertIn("snapshot drift", drift.stderr)
                stable.write_text("unchanged\n", encoding="utf-8")

                fixture.change_bytes()
                self.assertEqual(fixture.head_sha(), manifest["head_sha"])
                changed = action("init", "--input", str(request), run="ac01-changed-bytes")
                self.assertNotEqual(changed["snapshot_id"], started["snapshot_id"])
                self.assertNotEqual(changed["candidate_files"], files)
                self.assertIn("APPROVE", action("report")["markdown"])
                stale = subprocess.run(
                    [*CLI, "review", "run", "status", "--run", started["run_id"]],
                    cwd=root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(stale.returncode, 0)
                self.assertIn("snapshot drift", stale.stderr)

    @pytest.mark.level("e2e")
    def test_implement_resumes_nested_review_and_binds_published_version(self) -> None:
        self._implement_resumes_nested_review(archive=False)

    @pytest.mark.level("e2e")
    def test_managed_worktree_recovers_the_exact_reviewed_commit_and_archives_once(self) -> None:
        self._implement_resumes_nested_review(archive=True)

    def _implement_resumes_nested_review(self, *, archive: bool) -> None:
        from factory.project.profile_io import load_profile

        # Ledger and fresh launcher calls must validate the same check environment.
        environment = clean_environment()
        environment.pop("_", None)  # The POSIX launcher omits the previous command.
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        workflow = WorkflowFixture(self.addCleanup, programmatic=True)
        root = workflow.root
        with tempfile.TemporaryDirectory() as temporary:
            outside = Path(temporary)
            check = ReviewCommandProbe(root)
            full = check.argv("full")
            full[3] += (
                '\nprint(\'FACTORY_TEST_SELECTION {"mode":"full","selected":1,"completed":1}\')\n'
            )
            early = workflow.g["tasks"]["label"]["required_checks"][0]["execution"]
            extra_input = root / "engine-input.txt"
            if not archive:
                extra_input.write_text("first")
                early["inputs"] = [extra_input.name]
            early["mode"] = "filtered"
            early["argv"][2] = early["argv"][2].replace(
                REPORT_FULL_TEST, REPORT_FULL_TEST.replace("full", "filtered")
            )
            verify = {**workflow.verification_commands[0], "execution": early}
            profile = root / ".factory/project/custom.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text(
                yaml.safe_dump(
                    {
                        "id": "unit-fixture",
                        "gates": [
                            {
                                "id": "fixture-verify",
                                "at": ["implement.verify"],
                                "checks": [verify],
                            },
                            {
                                "id": "local-review",
                                "at": ["code-review.complete"],
                                "checks": [
                                    {
                                        "id": "full",
                                        "kind": "tests",
                                        "method": "Recorded full command",
                                        "level": "slice",
                                        "execution": {
                                            "argv": full,
                                            "cwd": ".",
                                            "timeout_seconds": 15,
                                        },
                                    }
                                ],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            for old in workflow.config["_project"]["files"]:
                workflow.config["_files"].pop(old)
            workflow.config["_project"] = load_profile(profile)
            workflow.config["_files"].update(workflow.config["_project"]["files"])
            baseline = ["AGENTS.md", profile.relative_to(root).as_posix()]
            if not archive:
                baseline.append(extra_input.name)
            fixture = ReviewCycleFixture(root, baseline_paths=baseline)
            if archive:
                (root / ".git/info/exclude").write_text(
                    ".factory/\nfixture-project.yaml\n", encoding="utf-8"
                )
            for path, expected in fixture.expected_files.items():
                if expected.before is None:
                    (root / path).unlink()
                else:
                    (root / path).write_bytes(expected.before)
            workflow.enable_verifier()
            workflow.g["tasks"]["label"]["scope"] = fixture.scope
            requirement = "Показать утверждённую подпись в приложении"
            workflow.g["sources"]["request"]["acceptance"][0]["requirement"] = requirement
            workflow.g["nodes"][0]["owns"] = fixture.scope
            initial = (
                workflow.ledger.init(workflow.g, workflow.config, pilot_bundle_sha256="a" * 64)
                if archive
                else workflow.init()
            )
            workflow.start("write-label")
            fixture.write_candidate()
            workflow.ledger.finish("write-label", workflow.report("write-label"))

            def cli(*args: str, in_process: bool = False) -> dict[str, Any]:
                argv = [*args, "--json"]
                if in_process:
                    completed = invoke_cli(argv, cwd=root)
                else:
                    completed = subprocess.run(
                        [*CLI, *argv], cwd=root, check=False, capture_output=True, text=True
                    )
                self.assertEqual(0, completed.returncode, (completed.stdout, completed.stderr))
                if in_process:
                    self.assertEqual("", completed.stderr)
                return dict(json.loads(completed.stdout))

            def sync(*args: str, in_process: bool = False) -> dict[str, Any]:
                result = cli(
                    "workflow", "review-sync", "verifier-label", *args, in_process=in_process
                )
                return dict(result["result"])

            with fixture.git_read_only() if os.name == "posix" and not archive else nullcontext():
                self.assertEqual("PASS", workflow.verify()["outcome"])
                request = outside / "manual.json"
                expected_request = final_review.request(
                    initial,
                    next(n for n in initial["graph"]["nodes"] if n["id"] == "verifier-label"),
                )
                write_json(request, expected_request)
                manual = cli(
                    "review",
                    "run",
                    "init",
                    "--run",
                    "ac01-manual-comparison",
                    "--input",
                    str(request),
                )
                manual_history = cli(
                    "review", "run", "history", "--run", manual["run_id"], in_process=True
                )
                manual_manifest = manual_history["subject"]["manifest"]
                final_review.require_manual_context(manual_manifest, expected_request)
                stale_context = deepcopy(manual_manifest)
                stale_context["context"]["sources"][0]["content"] += " Obsolete goal."
                with self.assertRaisesRegex(
                    ValueError, "Manual Review task or accepted requirements differ"
                ):
                    final_review.require_manual_context(stale_context, expected_request)
                preview = sync("--dry-run", in_process=True)
                self.assertNotIn("review_id", preview)
                self.assertFalse(workflow.ledger.read().get("review_bindings"))
                if not archive:
                    # The child commits first. A fresh Verify before link recovery
                    # must not replace the owner or change the child's intake.
                    save = workflow.ledger.save

                    def stop_before_link(*args: Any, **kwargs: Any) -> None:
                        if args[1] == "review_linked":
                            raise OSError("Lost child response")
                        save(*args, **kwargs)

                    with (
                        patch.object(workflow.ledger, "save", side_effect=stop_before_link),
                        self.assertRaisesRegex(OSError, "Lost child response"),
                    ):
                        workflow.ledger.sync_review("verifier-label")
                    prior = workflow.ledger.read()
                    reserved = prior["review_bindings"]["verifier-label"]
                    self.assertNotIn("review_id", reserved)
                    first = prior["nodes"]["verify-label"]["engine_verification"]["receipts"]
                    extra_input.write_text("second")
                    revision = deepcopy(prior["graph"])
                    revision["tasks"]["label"]["reason"] = "Recheck the updated fixture"
                    workflow.ledger.revise(revision, "Refresh verification")
                    self.assertNotEqual(workflow.verify()["receipts"], first)
                opened = sync()
                identifier = opened["run_id"]
                if not archive:
                    self.assertEqual(identifier, review_run.identifier(reserved["key"]))
                self.assertEqual(opened["snapshot_id"], manual["snapshot_id"])
                self.assertEqual(opened["candidate_files"], manual["candidate_files"])

                def review(name: str, *args: str, in_process: bool = False) -> dict[str, Any]:
                    return cli(
                        "review", "run", name, "--run", identifier, *args, in_process=in_process
                    )

                receipt = review("check", "--id", "full", "--request", "nested-full")
                self.assertEqual(receipt["snapshot_id"], opened["snapshot_id"])
                output = outside / "review-result.json"
                assess(review, output)
                original_ticket = review(
                    "assignment",
                    "--id",
                    "reviewer-main",
                    "--request",
                    "issue-main",
                    in_process=True,
                )["dispatch"]
                worker = (
                    "--id",
                    "reviewer-main",
                    "--dispatch",
                    original_ticket,
                    "--handle",
                    "main",
                )
                review("bind", *worker, "--request", "bind-main", in_process=True)
                restored = sync()
                self.assertEqual(restored["run_id"], identifier)
                self.assertTrue(any(original_ticket in command for command in restored["commands"]))
                self.assertEqual(
                    receipt, review("check", "--id", "full", "--request", "nested-full")
                )
                packet = review("packet", *worker)
                self.assertEqual(packet["candidate_files"], manual["candidate_files"])
                self.assertEqual(packet["check_receipts"]["full"], receipt)
                self.assertIn("review_rules", packet)
                self.assertEqual(packet["context"]["requirements"][0]["text"], requirement)
                if not archive:
                    intake = next(
                        item
                        for item in packet["context"]["sources"]
                        if item["id"] == "runtime-verification-receipts"
                    )
                    self.assertEqual(json.loads(intake["content"])["verify-label"], first)
                write_json(output, lens_results(packet, fixture.deleted_path))
                review("submit", *worker, "--input", str(output), "--request", "submit-main")

                manifest = review("history", in_process=True)["subject"]["manifest"]
                write_json(output, {**wire_identity(manifest), "code_verdict": "APPROVE"})
                published = review("finish", "--input", str(output), "--request", "nested-finish")
                self.assertEqual(published["pipeline_status"], "COMPLETE", published["errors"])

                repository = current_database().processes
                get_review = repository.get
                before = workflow.ledger.read()
                child_history = repository.history(root, identifier)

                def misowned_review(workspace: Path, run_id: str) -> ProcessRun:
                    saved = get_review(workspace, run_id)
                    if run_id == identifier:
                        saved.subject["implement_parent"] = "run-foreignowner"
                    return saved

                with (
                    patch.object(repository, "get", side_effect=misowned_review),
                    self.assertRaisesRegex(ValueError, "differs from the owned snapshot"),
                ):
                    workflow.ledger.sync_review("verifier-label")
                self.assertEqual(workflow.ledger.read(), before)
                self.assertEqual(repository.history(root, identifier), child_history)

                def interrupt(*args: Any, **kwargs: Any) -> None:
                    self.assertEqual(args[1], "review_linked")
                    raise OSError("Interrupted before saving the Implement report pointer")

                with (
                    patch.object(workflow.ledger, "save", side_effect=interrupt),
                    self.assertRaisesRegex(OSError, "Interrupted"),
                ):
                    workflow.ledger.sync_review("verifier-label")
                self.assertNotIn(
                    "report", workflow.ledger.read()["review_bindings"]["verifier-label"]
                )
                restored = sync()
                ref = restored["binding"]["report"]
                self.assertEqual(ref, published["report_ref"])
                self.assertEqual(sync()["binding"]["report"], ref)
                self.assertEqual(
                    review("report", "--version", str(ref["version"]))["reference"], ref
                )
                self.assertEqual(check.runs(), ["full"])
                workflow.start("verifier-label")
                verifier_packet = workflow.ledger.packet("verifier-label")
                self.assertEqual(verifier_packet["review_report"], ref)
                self.assertEqual(
                    verifier_packet["verifier_requirements"]["AC-01"]["requirement"], requirement
                )
                self.assertIn("--version", verifier_packet["review_report_command"])
                if os.name == "posix":
                    displayed = subprocess.run(
                        shlex.split(verifier_packet["review_report_command"]),
                        cwd=outside,
                        capture_output=True,
                        check=False,
                        text=True,
                    )
                    self.assertEqual(displayed.returncode, 0, displayed.stderr or displayed.stdout)
                    explicit = json.loads(displayed.stdout)
                    self.assertEqual(explicit["reference"], ref)
                    self.assertEqual(
                        explicit["result"]["source_requirements"][0]["text"], requirement
                    )
                    self.assertIn(requirement, explicit["markdown"])
                with self.assertRaisesRegex(ValueError, "Verifier must assess"):
                    workflow.ledger.finish("verifier-label", workflow.report("verifier-label"))
                assessments = {
                    key: {
                        "source": requirement["source"],
                        "status": "confirmed",
                        "observation": "The specified label is shown and the action is preserved",
                        "evidence": [f"{ref['review_id']}@{ref['version']}:full"],
                    }
                    for key, requirement in verifier_packet["verifier_requirements"].items()
                }
                missing = "Does the user's action create the expected history entry?"
                workflow.ledger.finish(
                    "verifier-label",
                    workflow.report(
                        "verifier-label",
                        "BLOCKED",
                        stage_result="EVIDENCE_MISSING",
                        verifier_assessments={
                            **assessments,
                            "task-goal": {
                                **assessments["task-goal"],
                                "status": "missing",
                                "observation": missing,
                                "evidence": [],
                            },
                        },
                    ),
                )
                blocked = workflow.ledger.read()["nodes"]["verifier-label"]
                self.assertEqual(blocked["status"], "blocked")
                if not archive:
                    extra_input.write_text("third")
                    workflow.ledger.reintake(
                        deepcopy(workflow.ledger.read()["graph"]),
                        "Owner refreshed a Verify-only input",
                        "owner:revision",
                    )
                    workflow.start("write-label")
                    workflow.ledger.finish("write-label", workflow.report("write-label"))
                    fresh = workflow.verify()["receipts"]["behavior"]
                    self.assertNotIn(fresh, first.values())
                with self.assertRaisesRegex(ValueError, "Resolve the open Verifier question"):
                    workflow.ledger.retry(
                        "verifier-label",
                        "review",
                        "Ask again without new evidence",
                        "Verifier finished",
                        dry_run=True,
                    )
                self.assertEqual(sync()["binding"]["report"], ref)

                evidence = [source_evidence(fixture.added_path)]

                def question(key: str, text: str) -> dict[str, Any]:
                    return {
                        "id": key,
                        "criterion_id": "SYS-INTENT",
                        "question": text,
                        "expected_evidence": "Locate the application output at the named boundary.",
                        "method": "direct",
                        "evidence": evidence,
                        "critical": False,
                    }

                def answer(key: str) -> dict[str, Any]:
                    return {
                        "question_id": key,
                        "criterion_id": "SYS-INTENT",
                        "status": "established",
                        "reason": "The inspected output includes the confirmed history entry.",
                        "evidence": evidence,
                    }

                def publish(key: str) -> dict[str, Any]:
                    write_json(output, {**wire_identity(manifest), "code_verdict": "APPROVE"})
                    return review("finish", "--input", str(output), "--request", key)

                write_json(
                    output,
                    {
                        "question": question("unrelated", "Does the previous label still render?"),
                        "assessment": answer("unrelated"),
                    },
                )
                review("question", "--input", str(output), "--request", "unrelated-question")
                unrelated = publish("publish-unrelated")["report_ref"]
                waiting = sync()
                self.assertEqual(waiting["binding"]["report"], ref)
                self.assertEqual(waiting["latest_report"], unrelated)
                self.assertEqual(workflow.ledger.read()["nodes"]["verifier-label"], blocked)

                write_json(
                    output,
                    {
                        "question": question("history-entry", missing),
                        "assessment": answer("history-entry"),
                    },
                )
                first = review("question", "--input", str(output), "--request", "history-q1")
                second = review("question", "--input", str(output), "--request", "history-q2")
                self.assertEqual(first, second)
                self.assertEqual(first["action"], "closed")
                self.assertIsNone(first["assignment"])
                supplement = publish("publish-supplement")["report_ref"]
                self.assertEqual(sync()["binding"]["report"], supplement)
                self.assertEqual(sync()["binding"]["report"], supplement)
                self.assertEqual(
                    workflow.ledger.read()["nodes"]["verifier-label"]["status"], "pending"
                )
                explained = cli(
                    "workflow", "explain", "verifier-label", "--dispatch", blocked["dispatch_id"]
                )["result"]
                self.assertFalse(explained["current"])
                self.assertEqual(explained["report_ref"], blocked["report_ref"])
                self.assertEqual(explained["report"]["report"]["outcome"], "BLOCKED")
                self.assertTrue(
                    any(event["event"] == "review_linked" for event in explained["events"])
                )
                self.assertEqual(review("report", "--version", "1")["reference"], ref)
                self.assertEqual(review("report", "--version", "2")["reference"], unrelated)
                self.assertEqual(check.runs(), ["full"])
                workflow.start("verifier-label")
                current = workflow.ledger.packet("verifier-label")
                self.assertEqual(current["review_report"], supplement)
                if not archive:
                    result = current["dependency_results"]["verify-label"]
                    self.assertEqual(
                        [row["execution_id"] for row in result["verification_receipts"]], [fresh]
                    )
                assessments["task-goal"]["evidence"] = [
                    f"{identifier}@{supplement['version']}:history-entry"
                ]
                workflow.ledger.finish(
                    "verifier-label",
                    workflow.report(
                        "verifier-label",
                        verifier_assessments=assessments,
                    ),
                )
                finished = workflow.ledger.read()
                finished["graph"]["tasks"]["label"]["outcome"] = "A new accepted task obligation"
                with self.assertRaisesRegex(ValueError, "Review obligations changed"):
                    verifier.accepted_review(root, finished, "verifier-label")

                if archive:
                    self._assert_managed_review_archive(workflow, fixture, outside / "control")
                    return

                write_json(
                    output,
                    {
                        "question": question(
                            "late-gap", "Does the new label carry the same meaning?"
                        ),
                        "assessment": answer("late-gap"),
                    },
                )
                review("question", "--input", str(output), "--request", "late-gap")
                write_json(
                    output,
                    {
                        **wire_identity(manifest),
                        "code_verdict": "RETHINK",
                        "semantic_gap": "The intended meaning still needs an owner decision.",
                    },
                )
                negative = review("finish", "--input", str(output), "--request", "late-verdict")
                self.assertEqual(negative["code_verdict"], "RETHINK")
                with self.assertRaisesRegex(ValueError, "newer Code Review publication blocks"):
                    workflow.ledger.accept("accept-label")
                self.assertEqual(sync()["binding"]["report"], negative["report_ref"])
                self.assertEqual(
                    workflow.ledger.read()["nodes"]["verifier-label"]["status"], "pending"
                )
                self.assertEqual(
                    review("report", "--version", str(supplement["version"]))["reference"],
                    supplement,
                )

            for database, count in (("workflow.sqlite3", 0), ("code-review.sqlite3", 2)):
                with closing(sqlite3.connect(root / ".factory/memory" / database)) as connection:
                    self.assertEqual(
                        connection.execute(
                            "SELECT count(*) FROM process_runs WHERE process='code-review'"
                        ).fetchone(),
                        (count,),
                    )
                    wrong_process = "planning" if count else "code-review"
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint"):
                        connection.execute(
                            "INSERT INTO process_runs VALUES (?,?,?,?,?,?,0,0)",
                            ("probe", wrong_process, "subject", "definitions", "handlers", "state"),
                        )
            receipt_path = os.environ.get("ANISTAR_REVIEW_CYCLE_TEST_RECEIPT")
            if receipt_path:
                write_json(
                    Path(receipt_path),
                    {
                        "implement_id": initial["run_id"],
                        "review_id": identifier,
                        "manual_comparison_id": manual["run_id"],
                        "reviewer_ticket": original_ticket,
                        "check_request": "nested-full",
                        "report_ref": ref,
                        "supplement": supplement,
                        "physical_runs": check.runs(),
                    },
                )

    def _assert_managed_review_archive(
        self, workflow: WorkflowFixture, fixture: ReviewCycleFixture, control: Path
    ) -> None:
        from factory.contracts.admission import WorkerScope
        from factory.contracts.runs import RunAddress
        from factory.environment import settings, use_environment
        from factory.isolated_runs.binding import CONTROL, Binding
        from factory.isolated_runs.contracts import TerminalAuthority, owned_outputs
        from factory.runtime import teacher
        from factory.runtime.implement_runtime import drive_managed_worktree_graph
        from factory.runtime.workflow import Ledger
        from factory.runtime.workflow_core import atomic_json
        from factory.runtime.workspace import managed_worktree_commit

        root = workflow.root.resolve()
        state = workflow.ledger.read()
        run_id = state["run_id"]
        checksum = state["pilot_bundle_sha256"]
        control.mkdir()
        binding = Binding(
            run_id=run_id,
            mode="worktree",
            workspace=str(root),
            config_path=".factory/factory.yaml",
            task="factory-pilot:sha256:" + checksum,
            pilot_bundle_sha256=checksum,
            base_sha=fixture.base_sha,
            terminal_authority=TerminalAuthority(request_sha256=checksum, accept_local_commit=True),
            worker_scope=WorkerScope(
                address=RunAddress(factory_id="fixture", run_id=run_id),
                resource_id=str(root),
                start_attempt_id="b" * 32,
            ),
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        with use_environment({**settings(), CONTROL: str(control)}):
            ledger = Ledger(root)
            ledger.accept("accept-label")
            with (
                patch(
                    "factory.runtime.scheduling.lifecycle_graph.telemetry.collect",
                    side_effect=OSError("archive interrupted"),
                ),
                self.assertRaisesRegex(OSError, "archive interrupted"),
            ):
                ledger.archive_managed_worktree("Managed Worktree accepted")
            reviewed = fixture.head_sha()
            self.assertNotEqual(fixture.base_sha, reviewed)
            self.assertEqual("active", ledger.read()["status"])
            with self.assertRaisesRegex(ValueError, "Code Review candidate changed"):
                verifier.accepted_review(root, ledger.read(), "verifier-label")

            fixture._git("switch", "-qc", "fixture-drift")
            (root / fixture.edited_path).write_text("Unreviewed content\n", encoding="utf-8")
            fixture._git("add", "--", fixture.edited_path)
            fixture._git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "--amend",
                "--no-gpg-sign",
                "-qm",
                "Unreviewed direct child",
            )
            with self.assertRaisesRegex(ValueError, "differs from the authorized terminal commit"):
                managed_worktree_commit(
                    root, control, binding, owned_outputs(ledger.read()["graph"])
                )
            self.assertFalse(Ledger(root).next_actions()["completion_eligible"])
            with self.assertRaises(ValueError):
                Ledger(root).archive_managed_worktree("Managed Worktree accepted")
            self.assertFalse(teacher.pending(root))
            fixture._git("switch", "-q", "main")
            self.assertEqual(reviewed, fixture.head_sha())
            exact = managed_worktree_commit(
                root, control, binding, owned_outputs(ledger.read()["graph"])
            )
            self.assertIsNotNone(exact)
            verifier.accepted_review(root, ledger.read(), "verifier-label", managed_commit=exact)

            archives: list[str] = []
            for _ in range(2):
                restarted = Ledger(root)
                drive_managed_worktree_graph(
                    restarted,
                    lambda _: None,
                    stopped=lambda: False,
                    finalize=lambda: archives.append(
                        Ledger(root).archive_managed_worktree("Managed Worktree accepted")
                    ),
                )
            self.assertEqual(1, len(archives))
            archived = Ledger(root).history.archived_state(root, run_id)
            self.assertEqual(reviewed, archived["isolated_accepted_sha"])
            self.assertEqual(reviewed, fixture.head_sha())
            self.assertEqual(1, len(teacher.pending(root)))
