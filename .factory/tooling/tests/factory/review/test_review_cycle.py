"""Exercise local Review intake and receipts on the public launcher."""

import json
import os
import shlex
import sqlite3
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from factory.database.provider import current_database
from factory.review.protocol.contracts import wire_identity
from factory.runtime import final_review, verifier
from tests import CLI
from tests.factory.review.cycle_fixture import RecordedCheck, ReviewCycleFixture
from tests.factory.review.fixture_protocol import source_evidence, write_json
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def assess(call: Callable[..., dict[str, Any]], output: Path) -> None:
    route = call("decision-packet")
    write_json(
        output,
        {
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
        },
    )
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
    def test_disabled_reaches_verifier_with_evidence_gap_and_no_review(self) -> None:
        workflow = WorkflowFixture(self.addCleanup)
        workflow.enable_verifier()
        workflow.config["implement"] = {"review_launch": "disabled"}
        workflow.init()
        workflow.start("write-label")
        (workflow.root / "lib/example.dart").write_text("changed", encoding="utf-8")
        workflow.ledger.finish("write-label", workflow.report("write-label"))
        workflow.start("verifier-label")
        packet = workflow.ledger.packet("verifier-label")
        self.assertNotIn("review_report", packet)
        self.assertNotIn("verify-label", workflow.ledger.read()["nodes"])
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
            checks = RecordedCheck(folder / "checks")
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

    def test_implement_resumes_nested_review_and_binds_published_version(self) -> None:
        from factory.project.profile_io import load_profile

        workflow = WorkflowFixture(self.addCleanup)
        root = workflow.root
        with tempfile.TemporaryDirectory() as temporary:
            outside = Path(temporary)
            check = RecordedCheck(outside / "physical")
            full = check.argv("full")
            full[3] += (
                '\nprint(\'FACTORY_TEST_SELECTION {"mode":"full","selected":1,"completed":1}\')\n'
            )
            profile = root / ".factory/project/custom.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text(
                yaml.safe_dump(
                    {
                        "id": "unit-fixture",
                        "gates": [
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
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            for old in workflow.config["_project"]["files"]:
                workflow.config["_files"].pop(old)
            workflow.config["_project"] = load_profile(profile)
            workflow.config["_files"].update(workflow.config["_project"]["files"])
            fixture = ReviewCycleFixture(
                root, baseline_paths=["AGENTS.md", profile.relative_to(root).as_posix()]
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
            early = workflow.g["tasks"]["label"]["required_checks"][0]["execution"]
            early["mode"] = "filtered"
            early["argv"][2] += (
                '\nprint(\'FACTORY_TEST_SELECTION {"mode":"filtered","selected":1,"completed":1}\')'
            )
            workflow.g["nodes"][0]["owns"] = fixture.scope
            initial = workflow.init()
            workflow.start("write-label")
            fixture.write_candidate()
            workflow.ledger.finish("write-label", workflow.report("write-label"))
            workflow.start("verify-label")
            workflow.ledger.finish("verify-label", workflow.report("verify-label"))

            def cli(*args: str) -> dict[str, Any]:
                completed = subprocess.run(
                    [*CLI, *args, "--json"], cwd=root, check=False, capture_output=True, text=True
                )
                self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
                return dict(json.loads(completed.stdout))

            def sync(*args: str) -> dict[str, Any]:
                return dict(cli("workflow", "review-sync", "verifier-label", *args)["result"])

            with fixture.git_read_only() if os.name == "posix" else nullcontext():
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
                manual_manifest = cli("review", "run", "history", "--run", manual["run_id"])[
                    "subject"
                ]["manifest"]
                final_review.require_manual_context(manual_manifest, expected_request)
                stale_context = deepcopy(manual_manifest)
                stale_context["context"]["sources"][0]["content"] += " Obsolete goal."
                with self.assertRaisesRegex(
                    ValueError, "Manual Review task or accepted requirements differ"
                ):
                    final_review.require_manual_context(stale_context, expected_request)
                preview = sync("--dry-run")
                self.assertNotIn("review_id", preview)
                self.assertFalse(workflow.ledger.read().get("review_bindings"))
                opened = sync()
                identifier = opened["run_id"]
                self.assertEqual(opened["snapshot_id"], manual["snapshot_id"])
                self.assertEqual(opened["candidate_files"], manual["candidate_files"])

                def review(name: str, *args: str) -> dict[str, Any]:
                    return cli("review", "run", name, "--run", identifier, *args)

                receipt = review("check", "--id", "full", "--request", "nested-full")
                self.assertEqual(receipt["snapshot_id"], opened["snapshot_id"])
                output = outside / "review-result.json"
                assess(review, output)
                original_ticket = review(
                    "assignment", "--id", "reviewer-main", "--request", "issue-main"
                )["dispatch"]
                worker = (
                    "--id",
                    "reviewer-main",
                    "--dispatch",
                    original_ticket,
                    "--handle",
                    "main",
                )
                review("bind", *worker, "--request", "bind-main")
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
                write_json(output, lens_results(packet, fixture.deleted_path))
                review("submit", *worker, "--input", str(output), "--request", "submit-main")

                manifest = review("history")["subject"]["manifest"]
                write_json(output, {**wire_identity(manifest), "code_verdict": "APPROVE"})
                published = review("finish", "--input", str(output), "--request", "nested-finish")
                self.assertEqual(published["pipeline_status"], "COMPLETE", published["errors"])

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
                        "assessment": {
                            "question_id": "history-entry",
                            "criterion_id": "SYS-INTENT",
                            "status": "open",
                            "reason": "Run the application history observation.",
                            "evidence": evidence,
                            "need": "execution",
                        },
                    },
                )
                first = review("question", "--input", str(output), "--request", "history-q1")
                second = review("question", "--input", str(output), "--request", "history-q2")
                self.assertEqual(first, second)
                self.assertEqual(first["action"], "tester")
                followup_node = first["assignment"]
                followup = review(
                    "assignment", "--id", followup_node, "--request", "history-offer"
                )["dispatch"]
                self.assertEqual(
                    review("assignment", "--id", followup_node, "--request", "history-offer-2")[
                        "dispatch"
                    ],
                    followup,
                )
                child_worker = ("--id", followup_node, "--dispatch", followup, "--handle", "tester")
                review("bind", *child_worker, "--request", "history-bind")
                write_json(output, answer("history-entry"))
                review(
                    "submit", *child_worker, "--input", str(output), "--request", "history-submit"
                )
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
                self.assertEqual(
                    workflow.ledger.packet("verifier-label")["review_report"], supplement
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
                        "followup_ticket": followup,
                        "supplement": supplement,
                        "physical_runs": check.runs(),
                    },
                )
