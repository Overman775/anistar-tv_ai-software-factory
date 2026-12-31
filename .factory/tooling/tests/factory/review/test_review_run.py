"""Behavioral regressions for standalone review planning and lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import chdir, closing, nullcontext
from copy import deepcopy
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
import yaml

from factory.project.profile_io import load_profile, snapshot
from factory.review.protocol.contracts import validate_manifest
from factory.review.protocol.plan import prepare, validate_plan
from factory.review.review_run import ManagedReviewJob
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.review.cycle_fixture import ReviewCommandProbe
from tests.factory.review.fixture_protocol import ProtocolFixture, identity, write_json
from tests.factory.review.test_review_cycle import assess

MAIN = "reviewer-main"


class ReviewRunTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_review_replay_never_acquires_a_replacement_worker_slot(self) -> None:
        from factory.review import review_run
        from factory.runtime.workflow_core import Invalid

        fixture = self.fixture()
        parser = review_run.build_parser()
        parent = "run-111111111111"
        config = {"_defaults": {"reviewer": "local"}, "profiles": {"local": {"runner": "native"}}}
        with chdir(fixture.root):
            run_id = review_run.initialize_request(fixture.manifest, "lease-retry")["run_id"]

            def call(action: str, *args: str) -> dict[str, Any]:
                return review_run.operate(parser.parse_args([action, "--run", run_id, *args]))

            self.prepare_reading(fixture, call)
            with (
                patch.object(review_run, "mutation", side_effect=lambda _: nullcontext(parent)),
                patch.object(review_run, "control_directory", return_value=fixture.root),
                patch.object(review_run, "read_binding") as binding,
                patch.object(review_run, "binding_config"),
                patch.object(review_run, "load_config", return_value=config),
                patch.object(review_run, "request_worker") as acquire,
            ):
                binding.return_value.local_generation = None
                assignment = ("assignment", "--id", MAIN, "--request", "first")
                before = review_run.record(run_id)
                with (
                    patch.object(review_run, "mutation", side_effect=Invalid("Stop was recorded")),
                    self.assertRaisesRegex(Invalid, "Stop was recorded"),
                ):
                    call(*assignment)
                self.assertEqual(review_run.record(run_id), before)
                with (
                    patch.object(
                        review_run, "_require_managed_parent", side_effect=Invalid("wrong parent")
                    ),
                    self.assertRaisesRegex(Invalid, "wrong parent"),
                ):
                    call(*assignment)
                self.assertEqual(review_run.record(run_id), before)
                acquire.assert_not_called()
                acquire.side_effect = Invalid("QUEUED_CAPACITY")
                with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                    call(*assignment)
                dispatch = acquire.call_args.args[1]
                acquire.side_effect = None
                acquire.reset_mock()
                packet = call(*assignment)
                self.assertEqual(dispatch, packet["dispatch"])
                acquire.assert_called_once_with(parent, dispatch, "native", review_id=run_id)
                worker = ("--id", MAIN, "--dispatch", dispatch, "--handle", "main-worker")
                bind = ("bind", *worker, "--request", "first-bind")
                acquire.side_effect = Invalid("QUEUED_CAPACITY")
                with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                    call(*bind)
                self.assertEqual(
                    "reserved", review_run.record(run_id).state.attempts[MAIN][-1].status
                )
                acquire.side_effect = None
                bound = call(*bind)
                acquire.reset_mock()
                self.assertEqual(packet, call(*assignment))
                self.assertEqual(bound, call(*bind))
                acquire.assert_not_called()
                call("stopped", *worker, "--evidence", "Confirmed worker exit")
                acquire.reset_mock()
                second = call("assignment", "--id", MAIN, "--request", "second")
                self.assertNotEqual(dispatch, second["dispatch"])
                acquire.assert_called_once_with(
                    parent, second["dispatch"], "native", review_id=run_id
                )
                acquire.reset_mock()
                self.assertEqual(packet, call(*assignment))
                acquire.assert_not_called()
                self.assertEqual(bound, call(*bind))
                acquire.assert_not_called()
                with self.assertRaises(Invalid):
                    call("bind", *worker, "--request", "unrelated")
                acquire.assert_not_called()

    @pytest.mark.level("integration")
    def test_managed_cancellation_checks_parent_and_preserves_pending_child_history(self) -> None:
        from factory.database.sqlite import graph_documents, review_db
        from factory.isolated_runs.receiver_reviews import owned_reviews
        from factory.paths import FACTORY_ROOT
        from factory.review import review_run, subject
        from factory.review.report_versions import ReviewClosure, ReviewRequest, origin_identity
        from factory.review.review_run import ManagedReviewOwner, cancel_managed_review
        from factory.runtime.contracts import State
        from factory.runtime.workflow_core import Invalid, graph_identity

        fixture = self.fixture()
        intake = fixture.root / "request.json"
        write_json(intake, fixture.manifest)
        with chdir(fixture.root):
            snapshot = subject.capture(fixture.manifest, FACTORY_ROOT)["manifest"]["snapshot_id"]
        owner = ManagedReviewOwner("run-111111111111", "review-change", snapshot, "a" * 64)
        other = ManagedReviewOwner(
            "run-222222222222", owner.node_id, owner.snapshot_id, owner.obligations
        )
        with chdir(fixture.root):
            review_run.initialize_request(fixture.manifest, owner.key, owner=owner)
            review_run.initialize_request(fixture.manifest, other.key, owner=other)
        parent = cast(
            State,
            {
                "run_id": owner.run_id,
                "final_review": {"launch": "auto"},
                "events": [
                    {
                        "event": "review_reserved",
                        "node": owner.node_id,
                        "request_id": owner.key,
                        "review_snapshot_id": owner.snapshot_id,
                        "review_obligations": owner.obligations,
                    }
                ],
            },
        )
        self.assertEqual(owned_reviews(parent), {owner.review_id: owner})
        with self.assertRaisesRegex(Invalid, "Review does not belong to the parent"):
            cancel_managed_review(fixture.root, owner, other.review_id, "Scoped stop")
        with chdir(fixture.root):
            for _ in range(2):
                cancel_managed_review(fixture.root, owner, owner.review_id, "Scoped stop")
        status = self.action(fixture, owner.review_id, "status")
        self.assertEqual(status["terminal"], "cancelled")
        self.assertEqual((status["reason"], status["cancelled_by"]), ("Scoped stop", owner.run_id))
        self.assertIsNone(self.action(fixture, other.review_id, "status")["terminal"])
        history = self.history(fixture, owner.review_id)
        self.assertTrue(history["subject"])
        self.action(
            fixture,
            other.review_id,
            "cancel",
            "--evidence",
            "Operator stopped first",
            "--actor",
            "coordinator",
        )
        from factory.review.report_versions import evidence_requests
        from factory.runtime.final_review import terminal_reviews

        other_parent = cast(
            State,
            {
                "run_id": other.run_id,
                "workspace": str(fixture.root.resolve()),
                "status": "cancelled",
                "final_review": {"launch": "auto"},
                "events": [
                    {
                        "event": "review_reserved",
                        "node": other.node_id,
                        "request_id": other.key,
                        "review_snapshot_id": other.snapshot_id,
                        "review_obligations": other.obligations,
                    }
                ],
            },
        )
        other_parent["events"].extend(
            terminal_reviews(
                fixture.root, other_parent, {other.review_id: other}, cancelling="Parent reconciles"
            )
        )
        other_requests, unstarted = evidence_requests(other_parent)
        operator_cut = fixture.root / "operator-cancelled-review.sqlite3"
        review_db.project_cuts(
            review_db.database_path(fixture.root),
            operator_cut,
            other_requests,
            unstarted,
            lambda _, __: {},
        )
        with closing(sqlite3.connect(operator_cut)) as selected:
            selected.execute("BEGIN")
            archived = review_db.read_cut(
                selected,
                other.review_id,
                review_db.cut_ids(selected)[other.review_id],
                other_requests[other.review_id],
            )
            original = review_db.read_boundary(selected, archived).state.facts
            self.assertEqual(
                (original["cancelled_by"], original["reason"]),
                ("coordinator", "Operator stopped first"),
            )
        projection = fixture.root / "archived-review.sqlite3"
        with chdir(fixture.root):
            terminal = review_run.record(owner.review_id)
        requested = ReviewRequest(
            parent=owner.run_id,
            workspace=str(fixture.root.resolve()),
            origin=origin_identity(terminal),
            snapshot=owner.snapshot_id,
            managed=True,
            reports=(),
            closure=ReviewClosure(
                revision=terminal.revision,
                state_id=graph_identity(["process-state", terminal.state.model_dump()]),
                terminal="cancelled",
            ),
        )
        with review_db.database(fixture.root, write=True) as source:
            subject_id = source.execute(
                "SELECT subject_id FROM process_runs WHERE run_id=?", (owner.review_id,)
            ).fetchone()[0]
            original_subject = graph_documents.read(source, "process-subject", subject_id)
            representation = json.dumps(original_subject, indent=1)
            source.execute(
                "UPDATE graph_documents SET payload=? WHERE id=?", (representation, subject_id)
            )
        review_db.project_cuts(
            review_db.database_path(fixture.root),
            projection,
            {owner.review_id: requested},
            (),
            lambda _, __: {},
        )
        with review_db.database(fixture.root) as source:
            unrelated_document = source.execute(
                "SELECT state_id FROM process_runs WHERE run_id=?", (other.review_id,)
            ).fetchone()[0]
        with closing(sqlite3.connect(projection)) as archive:
            self.assertEqual(
                archive.execute(
                    "SELECT payload FROM graph_documents WHERE id=?", (subject_id,)
                ).fetchone(),
                (representation,),
            )
            self.assertEqual(archive.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(archive.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                archive.execute("SELECT run_id,closed FROM process_runs").fetchall(),
                [],
            )
            self.assertEqual(
                archive.execute("SELECT DISTINCT run_id FROM process_transitions").fetchall(),
                [],
            )
            self.assertIsNone(
                archive.execute(
                    "SELECT 1 FROM graph_documents WHERE id=?", (unrelated_document,)
                ).fetchone()
            )
        with review_db.database(fixture.root, write=True) as source:
            source.execute(
                "UPDATE graph_documents SET payload=? WHERE id=?",
                ('{"x":1,"x":2}', subject_id),
            )
        invalid_copy = fixture.root / "invalid-review.sqlite3"
        with self.assertRaisesRegex(Invalid, "Duplicate graph input object key"):
            review_db.project_cuts(
                review_db.database_path(fixture.root),
                invalid_copy,
                {owner.review_id: requested},
                (),
                lambda _, __: {},
            )
        self.assertFalse(invalid_copy.exists())

    @pytest.mark.level("unit")
    def test_deleted_test_text_reading_follows_the_accepted_role(self) -> None:
        from factory.review import group_reading, grouping, test_context
        from factory.review.grouping_records import Operation
        from factory.review.source_lines import source_lines
        from tests.factory.review.test_grouping import LIMITS, feature, run_at

        run = run_at("deleted-test-roles")
        operations: list[Operation] = [feature("lib/payment.dart", 5)]
        texts = {
            "test/receipt.hxx": "checkOneReceipt();\nverifyAmount();\n",
            "support/refund.scenario": "verify refund amount\n",
            "test/test_refund.py": "def test_amount():\n    amount = 27\n\f\n    assert amount == 27\n",
            "test/goldens/receipt.png": "\0",
        }
        for path, text in texts.items():
            operations.append(
                {
                    "id": path,
                    "role": "test",
                    "kind": "delete",
                    "old": path,
                    "new": None,
                    "additions": 0,
                    "deletions": 0 if text == "\0" else len(source_lines(text)),
                }
            )
        diff = "".join(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ /dev/null\n"
            f"@@ -1,{len(source_lines(text))} +0,0 @@\n"
            + "".join("-" + line for line in StringIO(text))
            for path, text in texts.items()
            if text != "\0"
        )
        grouping.prepare(run, operations, LIMITS, run.run_id, diff=diff)
        with patch.object(test_context, "CandidateMaterial") as material:
            material.return_value.text.side_effect = lambda path, side: texts[path]
            self.assertEqual(
                test_context.reading_errors(run, {}),
                [
                    f"Read the entire deleted test source on the old side: {path}"
                    for path in list(texts)[:3]
                ],
            )
            for index in (2, 3, 4):
                group_reading.read_file(
                    run, "main", index, "old", read_source=material.return_value.text
                )
            self.assertEqual(test_context.reading_errors(run, {}), [])
            from factory.review.protocol.evidence import quote_matches

            self.assertTrue(quote_matches(texts["test/test_refund.py"], 4, "assert amount == 27"))
            self.assertFalse(quote_matches(texts["test/test_refund.py"], 5, "assert amount == 27"))

    def check_read_clients(self, root: Path, job: ManagedReviewJob, number: int) -> dict[str, Any]:
        from factory.isolated_runs.linux_supervisor import ReviewToolBinding, _pilot_mcp_request
        from factory.isolated_runs.macos_worker import _mcp_tool_request, _mcp_tool_result
        from factory.review import review_run
        from factory.runtime.implement_runtime import AttemptAddress, worker_report_ingress
        from factory.runtime.workflow import Ledger

        channel = root.parent / "r"
        address = AttemptAddress(
            job.parent,
            job.transport_node,
            job.dispatch,
            job.operation("prompt"),
            job.handle,
            job.generation,
        )
        ticket = {
            "review_id": job.review_id,
            "node": job.node,
            "dispatch": job.dispatch,
            "handle": job.handle,
            "submission": "submit",
        }
        args = {"action": "read_test", "value": {"operation": number, "side": "old"}}
        binding = ReviewToolBinding(job.review_id, job.node, job.role, job.dispatch, job.handle)
        with worker_report_ingress(
            Ledger(root),
            address,
            channel,
            worker_uid=os.geteuid(),
            worker_gid=os.getegid(),
            review_delivery=partial(review_run.managed_review_reply, root, job),
            local=True,
        ):
            mac = _mcp_tool_request(args, job.transport_node, job.dispatch, ticket)
            response = _mcp_tool_result(str(channel), mac)
            self.assertFalse(response.get("isError"), response)
            page = json.loads(cast(Any, response["content"])[0]["text"])
            linux = _pilot_mcp_request(
                str(channel), job.transport_node, job.dispatch, args, review=binding
            )
            self.assertEqual(linux, page)
            packet = review_run.managed_review_packet(root, job, tool_enabled=False)
            self.assertIn("group-read", packet["test_reading"])
            with patch.dict(os.environ, FACTORY_PILOT_REPORT_SOCKET=str(channel)):
                cli = invoke_cli(
                    [
                        "review",
                        "run",
                        "group-read",
                        "--run",
                        job.review_id,
                        "--id",
                        job.node,
                        "--dispatch",
                        job.dispatch,
                        "--handle",
                        job.handle,
                        "--operation",
                        str(number),
                        "--side",
                        "old",
                    ],
                    cwd=root,
                )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertEqual(json.loads(cli.stdout), page)
            return dict(page)

    @pytest.mark.level("integration")
    def test_managed_test_context_can_be_corrected_on_the_same_ticket_and_read_in_qa(self) -> None:
        from factory.database.provider import current_database
        from factory.paths import FACTORY_ROOT
        from factory.review import review_run, subject
        from factory.review.protocol.contracts import wire_identity
        from tests.factory.review.cycle_fixture import ReviewCycleFixture
        from tests.factory.review.test_review_cycle import assessment_for, lens_results

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = folder / "project"
        profile = root / ".factory/project/project.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text("id: managed-context-fixture\n", encoding="utf-8")
        (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
        removed = "tests/test_removed.py"
        (root / "tests").mkdir()
        (root / removed).write_text("# coverage\n" * 500 + "assert previous()\n", encoding="utf-8")
        fixture = ReviewCycleFixture(
            root, baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md", removed]
        )
        (root / removed).unlink()
        test_path = "tests/test_history.py"
        (root / test_path).write_text("def test_history():\n    assert 1 == 1\n", encoding="utf-8")
        checks = ReviewCommandProbe(root)
        parent = "run-" + "a" * 12
        with chdir(root):
            raw: dict[str, Any] = {
                "mode": "local",
                "target": "Scope the test context with the managed Review",
                "base_sha": fixture.base_sha,
                "scope_files": [*fixture.scope, test_path, removed],
                "context": {
                    "sources": [
                        {
                            "id": "request",
                            "locator": "user:request",
                            "content": "Record the return",
                            "captured_at": "fixture",
                        }
                    ],
                    "requirements": [
                        {"id": "AC1", "source_id": "request", "text": "Record the return"}
                    ],
                    "limitations": [],
                    "pr": None,
                },
                "command_selection_reason": "Registered fixture check",
                "additional_checks": [
                    {
                        "id": "tests",
                        "method": "Verify the fixture",
                        "execution": {"argv": checks.argv("tests")},
                    }
                ],
            }
            candidate, _ = subject.capture_local(
                root, FACTORY_ROOT, base=fixture.base_sha, scope=raw["scope_files"], profile=None
            )
            owner = review_run.ManagedReviewOwner(
                parent, "review-change", candidate["id"], "1" * 64
            )
            opened = review_run.initialize_request(raw, owner.key, candidate=candidate, owner=owner)
            review_id = opened["run_id"]
            repository = current_database().processes
            wrong_parent = "run-" + "f" * 12

            def assert_wrong_parent_cannot_reserve() -> None:
                previous = repository.get(root, review_id)
                history = repository.history(root, review_id)
                with self.assertRaisesRegex(ValueError, "belongs to another Implement run"):
                    review_run.managed_review_job(root, wrong_parent, review_id)
                self.assertEqual(previous, repository.get(root, review_id))
                self.assertEqual(history, repository.history(root, review_id))

            assert_wrong_parent_cannot_reserve()

            def start_job(node: str) -> tuple[review_run.ManagedReviewJob, dict[str, Any]]:
                job = review_run.managed_review_job(root, parent, review_id)
                assert job is not None
                self.assertEqual(job.node, node)
                assert_wrong_parent_cannot_reserve()
                self.assertEqual(job, review_run.managed_review_job(root, parent, review_id))
                review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
                review_run.managed_review_checkpoint(
                    root, job, "prompt", {"operation_key": job.operation("prompt")}
                )
                return job, review_run.managed_review_packet(root, job)

            def submit(
                job: review_run.ManagedReviewJob, action: str, value: dict[str, Any]
            ) -> None:
                review_run.managed_review_reply(
                    root,
                    job,
                    {
                        "action": "review-submit",
                        "review_id": review_id,
                        "node": job.node,
                        "dispatch": job.dispatch,
                        "handle": job.handle,
                        "submission": action,
                        "value": value,
                    },
                )

            def seal(job: review_run.ManagedReviewJob) -> None:
                review_run.managed_review_checkpoint(
                    root,
                    job,
                    "sealed",
                    {"proof_id": "c" * 64, "operation_key": job.operation("prompt")},
                )

            decision, packet = start_job("managed-review-decision")
            submit(decision, "decision-submit", assessment_for(packet))
            seal(decision)

            reviewer, packet = start_job(MAIN)
            self.assertIn("read_test", packet["test_reading"])
            self.assertIn("next_start", packet["test_reading"])
            [operation] = packet["test_context_submission"]["operations"]
            tests = packet["reading"]["context_tests"]
            self.assertEqual(
                next(row["new"] for row in tests if row["number"] == operation), test_path
            )
            deleted = next(row["number"] for row in tests if row["old"] == removed)
            reports = lens_results(packet, fixture.deleted_path)
            with self.assertRaisesRegex(ValueError, "Invalid managed Review test context"):
                submit(reviewer, "submit", reports)
            unclear = {"relation": "unclear", "reason": "Needs changed fragments"}
            value = {**reports, "test_context": {str(operation): unclear}}
            missing = "Missing managed Review test reading receipts"
            with self.assertRaisesRegex(ValueError, missing):
                submit(reviewer, "submit", value)
            attempt = review_run.managed_review_state(root, reviewer)
            self.assertEqual((attempt.dispatch, attempt.status), (reviewer.dispatch, "running"))
            self.assertFalse(any("managed_reply" in row for row in attempt.evidence))

            def read(**fields: Any) -> dict[str, Any]:
                result = review_run.managed_review_reply(
                    root,
                    reviewer,
                    {
                        "action": "review-read-test",
                        "review_id": review_id,
                        "node": reviewer.node,
                        "dispatch": reviewer.dispatch,
                        "handle": reviewer.handle,
                        "submission": "submit",
                        "value": {"operation": deleted, "side": "old", **fields},
                    },
                )
                assert isinstance(result, dict)
                return result

            previous = repository.get(root, review_id)
            for bad in (
                {"operation": True},
                {"operation": 1},
                {"path": test_path},
                {"side": "new"},
                {"start": 0},
                {"limit": 501},
            ):
                with self.assertRaises(ValueError):
                    read(**bad)
            with patch("factory.runtime.implement_runtime._REPORT_LIMIT", 100):
                with self.assertRaisesRegex(ValueError, "response is too large"):
                    read()
            self.assertEqual(previous, repository.get(root, review_id))
            page = (
                self.check_read_clients(root, reviewer, deleted)
                if sys.platform in {"darwin", "linux"} and os.geteuid() != 0
                else read()
            )
            self.assertEqual(
                (page["next_start"], page["text"].splitlines()), (501, ["# coverage"] * 500)
            )
            previous = repository.get(root, review_id)
            self.assertEqual(read(), page)
            self.assertEqual(previous, repository.get(root, review_id))
            explained = {"relation": "explained", "reason": "The test exercises return history"}
            with self.assertRaisesRegex(ValueError, missing):
                submit(reviewer, "submit", {**reports, "test_context": {str(operation): explained}})
            last = read(start=page["next_start"])
            self.assertEqual((last["next_start"], last["text"]), (None, "assert previous()"))
            with self.assertRaisesRegex(ValueError, missing):
                submit(reviewer, "submit", value)
            self.assertIn("test_history", read(operation=operation, side="new")["text"])
            for invalid in (
                {str(operation): explained, "99": explained},
                {str(operation): {**explained, "reason": 1}},
                {str(operation): {**explained, "extra": True}},
            ):
                with self.assertRaisesRegex(ValueError, "Invalid managed Review test context"):
                    submit(reviewer, "submit", {**reports, "test_context": invalid})
            submit(reviewer, "submit", value)
            with self.assertRaises(ValueError):
                read()
            seal(reviewer)

            qa, packet = start_job("managed-review-qa")
            self.assertEqual(
                packet["reviewer_test_context"],
                [{"operation": operation, "path": test_path, **unclear}],
            )
            decision_body = {**wire_identity(packet), "code_verdict": "APPROVE"}
            with self.assertRaisesRegex(ValueError, "Invalid managed QA reply"):
                submit(qa, "finish", {**decision_body, "test_context": {str(operation): explained}})
            citation = {
                "kind": "inspection",
                "path": test_path,
                "line": 1,
                "quote": "assert 1 == 1",
            }
            effect = {
                "requirement_id": "AC1",
                "description": "Record the return",
                "evidence": [citation],
            }
            decision_body["effects"] = [effect]
            previous = repository.get(root, review_id)
            with self.assertRaisesRegex(ValueError, "Invalid managed QA effect evidence"):
                submit(qa, "finish", decision_body)
            self.assertEqual(previous, repository.get(root, review_id))
            self.assertEqual(qa, review_run.managed_review_job(root, parent, review_id))
            citation["line"] = 2
            decision_body["added_findings"] = [
                {
                    "finding_id": "QA-1",
                    "path": test_path,
                    "line": 2,
                    "rule": "Assert the required behavior",
                    "description": "The new assertion passes without recording a return.",
                    "fix": "Assert the stored return history.",
                    "severity": "high",
                    "confidence": "high",
                    "evidence": [{"kind": "source", "path": test_path, "line": 2, "side": "new"}],
                }
            ]
            with self.assertRaisesRegex(ValueError, "Invalid managed QA reply"):
                submit(qa, "finish", decision_body)
            self.assertEqual(previous, repository.get(root, review_id))
            self.assertEqual(qa, review_run.managed_review_job(root, parent, review_id))
            decision_body["code_verdict"] = "NEEDS_WORK"
            submit(qa, "finish", decision_body)
            seal(qa)
            state = review_run.record(review_id).state
            self.assertEqual(state.terminal, "completed")
            self.assertEqual(state.facts["final"][0]["result"]["behavior_effects"], [effect])
            self.assertEqual(state.facts["final"][0]["result"]["code_verdict"], "NEEDS_WORK")

    @pytest.mark.level("integration")
    def test_status_does_not_create_uninitialized_run(self) -> None:
        f = self.fixture()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        result = self.call(f, "status", "--run", run)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(run.exists())
        result = self.call(f, "init", "--input", request, "--run", run)
        self.assertEqual(0, result.returncode, result.stderr)

    @pytest.mark.level("integration")
    def test_status_without_intake_does_not_initialize_the_review_database(self) -> None:
        f = self.fixture()
        run = f.root / "run"
        run.mkdir()
        result = self.call(f, "status", "--run", run)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((f.root / ".factory/memory/code-review.sqlite3").exists())

    @pytest.mark.level("e2e")
    def test_pr_review_completes_with_sha256_and_broken_candidate_project_yaml(self) -> None:
        self.git_review("pr")

    @pytest.mark.level("e2e")
    def test_branch_review_completes_against_accepted_policy(self) -> None:
        self.git_review("branch")

    def git_review(self, mode: str) -> None:
        from factory.project.project import review_snapshot
        from tests.fixture_bundle import ROOT as fixture

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            f = ProtocolFixture(root, mode=mode)
            bundle = root / ".factory"
            shutil.copytree(fixture, bundle)
            from tests.ocr_fixture import provision

            provision(root)
            project = bundle / "project/project.yaml"
            project.write_text(
                """id: accepted
documents:
  author-guide: {path: author-guide.md}
  review-guide: {path: review-guide.md}
  concealed-guide: {path: closed-guide.md}
  coordinator-guide: {path: coordinator-guide.md}
rules:
  coordinator:
    - id: intake-guide
      for: {processes: [code-review], stages: [review]}
      documents: [coordinator-guide]
  worker:
    - id: author-guide
      for: {processes: [code-review], stages: [work]}
      documents: [author-guide]
    - id: review-guide
      for: {processes: [code-review], stages: [review]}
      documents: [review-guide, concealed-guide]
""",
                encoding="utf-8",
            )
            (root / "AGENTS.md").write_text("Accepted policy.", encoding="utf-8")
            (project.parent / "review-filters.yaml").write_text(
                'secret_patterns: ["closed-guide.md"]\n'
            )
            (root / "closed-guide.md").write_text("Private synthetic review fixture marker.")
            (root / "coordinator-guide.md").write_text("Fixture reserved for Review intake.")
            link = root / "lib/reference.txt"

            def git(*args: str) -> bytes:
                return subprocess.check_output(["git", "-C", str(root), *args])

            def commit(message: str) -> str:
                git(
                    "add",
                    "--",
                    ".factory/project/project.yaml",
                    ".factory/project/review-filters.yaml",
                    ".factory/graphs/code-review.yaml",
                    "AGENTS.md",
                    "review-check.py",
                    "review-guide.md",
                    "closed-guide.md",
                    "coordinator-guide.md",
                    f.path,
                    *([link.relative_to(root).as_posix()] if os.name != "nt" else []),
                )
                git(
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-qm",
                    message,
                )
                return git("rev-parse", "HEAD").decode().strip()

            git("init", "-q", "--object-format=sha256")
            (root / f.path).parent.mkdir()
            (root / f.path).write_text("int value = 0;\n", encoding="utf-8")
            if os.name != "nt":
                link.symlink_to("ordinary-baseline.txt")
            guide = root / "review-guide.md"
            guide.write_text("Review reference from baseline.", encoding="utf-8")
            tool = root / "review-check.py"
            tool.write_text(
                "from pathlib import Path\nprint('accepted tool', Path('"
                + f.path
                + "').read_text().strip())\n"
            )
            base = commit("baseline")
            pinned = review_snapshot(root, base)
            self.assertEqual(
                {"AGENTS.md", "review-guide.md", "closed-guide.md", "coordinator-guide.md"},
                pinned["documents"].keys(),
            )

            git("rm", "--", "review-guide.md")
            git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "missing review guide",
            )
            with self.assertRaisesRegex(ValueError, "review-guide.md"):
                review_snapshot(root, git("rev-parse", "HEAD").decode().strip())
            git("restore", "--source", base, "--", "review-guide.md")

            (bundle / "graphs/code-review.yaml").write_text(
                "id: code-review\nentry: broken-candidate-graph\n"
            )
            project.write_text("broken: [", encoding="utf-8")
            (root / f.path).write_text("int value = 1;\n", encoding="utf-8")
            if os.name != "nt":
                link.unlink()
                link.symlink_to("ordinary-candidate.txt")
            tool.write_text("print('candidate tool')\n")
            head = commit("change under review")
            del f.manifest["diff_file"]
            del f.manifest["diff_sha256"]
            f.manifest.update(
                base_sha=base,
                head_sha=head,
                project_policy=pinned,
                scope_files=[
                    ".factory/graphs/code-review.yaml",
                    ".factory/project/project.yaml",
                    f.path,
                    "review-check.py",
                    *([link.relative_to(root).as_posix()] if os.name != "nt" else []),
                ],
            )
            if mode == "pr":
                f.manifest["context"]["pr"]["head_sha"] = head
            f.manifest["additional_checks"] = [
                {
                    "id": "accepted-tool",
                    "method": "Check candidate with accepted script",
                    "execution": {
                        "argv": [sys.executable, "-B", "review-check.py"],
                        "cwd": ".",
                        "inputs": [f.path],
                    },
                }
            ]
            f.rebind()
            request, run = root / "request.json", root / "run"
            write_json(request, f.manifest)

            neighbor = root / "unrelated checkout"
            neighbor.mkdir()
            subprocess.run(["git", "init", "-q", str(neighbor)], check=True)
            (neighbor / "notes.md").write_text("Unrelated baseline.\n")
            subprocess.run(["git", "-C", str(neighbor), "add", "notes.md"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(neighbor),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-qm",
                    "unrelated",
                ],
                check=True,
            )
            (neighbor / "notes.md").write_text("Unrelated unstaged change.\n")
            neighbor_before = (neighbor / ".git/index").read_bytes()
            environment = dict(
                os.environ,
                GIT_DIR=str(neighbor / ".git"),
                GIT_WORK_TREE=str(neighbor),
                GIT_INDEX_FILE=str(neighbor / ".git/index"),
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="core.fileMode",
                GIT_CONFIG_VALUE_0="false",
            )

            def launch(*args: str | Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [*CLI, *map(str, args)],
                    cwd=root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                )

            def cli(command: tuple[str, ...], *args: str | Path) -> dict[str, Any]:
                result = launch(*command, *args)
                self.assertEqual(0, result.returncode, result.stderr)
                value: dict[str, Any] = json.loads(result.stdout)
                return value

            runner = ("review", "run")
            raw = deepcopy(f.manifest)
            raw["project_policy"]["documents"]["review-guide.md"]["content"] = "Changed input."
            from factory.project.profile_io import fingerprint
            from factory.review import subject

            raw["project_policy"]["documents"]["review-guide.md"]["sha256"] = hashlib.sha256(
                b"Changed input."
            ).hexdigest()
            raw["project_policy"]["sha256"] = fingerprint(
                {k: v for k, v in raw["project_policy"].items() if k != "sha256"}
            )
            with chdir(root), self.assertRaisesRegex(ValueError, "differs from accepted"):
                subject.accepted_revision(raw, bundle)
            candidate_path = root / f.path
            candidate = candidate_path.read_bytes()
            candidate_path.write_bytes(candidate + b"\n// uncommitted\n")
            try:
                dirty = launch(*runner, "init", "--input", request, "--run", "dirty-checkout")
                self.assertNotEqual(0, dirty.returncode)
                self.assertIn("clean checkout at pinned head", dirty.stderr)
            finally:
                candidate_path.write_bytes(candidate)
            patch_request = root / "patch-request.json"
            write_json(patch_request, {**f.manifest, "diff_file": "provided.diff"})
            rejected = launch(*runner, "init", "--input", patch_request, "--run", "supplied-patch")
            self.assertNotEqual(0, rejected.returncode)
            self.assertIn("Review prepares the comparison patch", rejected.stderr)
            cli(runner, "init", "--input", request, "--run", run)
            outcome = cli(
                runner,
                "check",
                "--id",
                "accepted-tool",
                "--run",
                run,
                "--request",
                "accepted-tool-check",
            )
            self.assertEqual("PASS", outcome["status"])
            self.assertNotIn("stdout_excerpt", outcome["commands"][0])
            self.assertNotIn("stdout_path", outcome["commands"][0])
            from factory.database.provider import current_database
            from factory.review.review_run import identifier

            stored = current_database().processes.get(root, identifier(run))
            self.assertIn(
                "accepted tool int value = 1;",
                stored.state.facts["checks"]["accepted-tool"][-1]["commands"][0]["stdout_excerpt"],
            )
            view = cli(runner, "diagram", "--run", run)
            self.assertNotIn("broken-candidate-graph", view["mermaid"])
            self.assertIn("code-review/command", view["mermaid"])

            def action(name: str, *args: str) -> dict[str, Any]:
                return cli(runner, name, "--run", run, *args)

            output = root / "review-output.json"
            decision = action("decision-packet")
            self.assertIn("Fixture reserved for Review intake.", json.dumps(decision))
            self.assertNotIn("Private synthetic review fixture marker.", json.dumps(decision))
            assess(action, output)
            assignment = action("assignment", "--id", MAIN, "--request", "main-ticket")
            self.assertNotIn("Fixture reserved for Review intake.", json.dumps(assignment))
            self.assertNotIn("Private synthetic review fixture marker.", json.dumps(assignment))
            self.assertNotIn(
                "Private synthetic review fixture marker.", json.dumps(action("history"))
            )
            self.assertEqual(neighbor_before, (neighbor / ".git/index").read_bytes())
            self.assertEqual((base, head), (assignment["base_sha"], assignment["head_sha"]))
            self.assertEqual(64, len(assignment["head_sha"]))
            self.assertEqual(
                "Review reference from baseline.",
                next(
                    row["content"]
                    for row in assignment["worker_rules"]
                    if row["source"] == "review-guide.md"
                ),
            )
            worker = ("--id", MAIN, "--dispatch", assignment["dispatch"], "--handle", "main-worker")
            action("bind", *worker)
            action("note", *worker, "--evidence", "Inspected the pinned change")
            reopened = action("packet", *worker)
            self.assertEqual(assignment["snapshot_id"], reopened["snapshot_id"])
            self.assertEqual(set(f.registry), set(reopened["directions"]))
            self.assertFalse({"reports", "reviewers", "verdict", "findings"} & reopened.keys())
            write_json(output, {"reports": [{**lens, **identity(reopened)} for lens in f.lenses]})
            action("submit", *worker, "--input", str(output))
            write_json(output, {**f.qa, **identity(reopened)})
            result = action("finish", "--input", str(output))
            self.assertEqual("COMPLETE", result["pipeline_status"], result.get("errors"))
            self.assertEqual({MAIN}, self.history(f, run)["state"]["attempts"].keys())

    @pytest.mark.level("integration")
    def test_unknown_returned_id_cannot_create_another_run(self) -> None:
        f = self.fixture()
        request = f.root / "request.json"
        write_json(request, f.manifest)
        identifier = "code-review-" + "a" * 28
        result = self.call(f, "init", "--input", request, "--run", identifier)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Unknown review ID", result.stderr)
        self.assertFalse((f.root / ".factory/memory/code-review.sqlite3").exists())

    @pytest.mark.level("integration")
    def test_records_without_a_pinned_policy_are_not_adopted(self) -> None:
        from factory.database.provider import current_database
        from factory.processes.records import ProcessRun, ProcessState

        f = self.fixture()
        prior_id = "code-review-" + "a" * 28
        current_database().processes.create(
            f.root,
            ProcessRun(
                run_id=prior_id,
                process="code-review",
                subject={},
                definitions={},
                handlers={},
                state=ProcessState(phase="intake"),
                revision=0,
            ),
        )
        request = f.root / "request.json"
        write_json(request, f.manifest)
        saved = self.action(f, prior_id, "status")
        self.assertFalse(saved["handlers_match"])
        self.assertEqual(saved["command"], ["review", "run", "status", "--run", prior_id])
        for action, args in (("report", ()), ("init", ("--input", request))):
            with self.subTest(action=action):
                attempt = self.call(f, action, "--run", prior_id, *args)
                self.assertNotEqual(attempt.returncode, 0)
                self.assertIn(
                    "Review has no accepted rule policy. Start a new run.", attempt.stderr
                )
        fresh = self.action(f, "fresh-policy-run", "init", "--input", str(request))
        self.assertNotEqual(prior_id, fresh["run_id"])

    @pytest.mark.level("integration")
    def test_interrupted_check_retains_its_reservation_and_prevents_second_execution(self) -> None:
        f = self.fixture()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        created = self.call(f, "init", "--input", request, "--run", run)
        self.assertEqual(0, created.returncode, created.stderr)
        check = f.manifest["checks"][0]["id"]
        script = """import os,sys
from unittest.mock import patch
from factory.review.review_run import check
from factory.review.command_execution import run_command
def stop(*args, **kwargs):
    from pathlib import Path
    result = run_command(*args, **kwargs)
    Path(result["stdout_path"]).write_bytes(b"x" * (24 * 1024 + 33))
    os._exit(32)
with patch('factory.review.command_execution.run_command', side_effect=stop):
    check(sys.argv[1],sys.argv[2],'interruption')
"""
        exited = subprocess.run(
            [sys.executable, "-c", script, str(run), check],
            cwd=f.root,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3])},
            check=False,
        )
        self.assertEqual(32, exited.returncode, exited.stderr)
        for request_key, reason in (
            ("interruption", "unknown outcome"),
            ("second-request", "unresolved owner"),
        ):
            result = self.call(f, "check", "--run", run, "--id", check, "--request", request_key)
            self.assertNotEqual(0, result.returncode)
            self.assertIn(reason, result.stderr)
        status = json.loads(self.call(f, "status", "--run", run).stdout)
        self.assertEqual("interruption", status["outstanding_checks"][check]["request"])
        self.assertEqual(1, len(self.history(f, run)["events"]))
        resume = (
            "reconcile-check",
            "--id",
            check,
            "--run",
            run,
            "--original-request",
            "interruption",
            "--evidence",
            "Observed original child and process stopped",
            "--request",
            "observed-stop",
        )
        self.assertNotEqual(
            0, self.call(f, "cancel", "--run", run, "--evidence", "Owner cancelled").returncode
        )
        self.assertIn("reconcile-check", str(status["commands"]))
        recovered = self.call(f, *resume)
        self.assertEqual(0, recovered.returncode, recovered.stderr)
        self.assertEqual("BLOCKED", json.loads(recovered.stdout)["status"])
        self.assertEqual(recovered.stdout, self.call(f, *resume).stdout)

        with chdir(f.root):
            from factory.database.sqlite import graph_documents, review_db
            from factory.review import review_run
            from factory.review.command_execution import capture_command_evidence
            from factory.review.report_versions import (
                ReviewRequest,
                origin_identity,
                versioned_report,
            )
            from factory.review.retained_evidence import EXCERPT_BYTES
            from factory.runtime.workflow_core import Invalid

            saved = review_run.record(run)
            reference, _ = versioned_report(saved)
            target = f.root / "detached-review.sqlite3"
            requested = ReviewRequest(
                parent="run-fixture-parent",
                workspace=str(f.root.resolve()),
                origin=origin_identity(saved),
                snapshot=reference["snapshot_id"],
                managed=False,
                reports=(reference,),
                closure=None,
            )
            review_db.project_cuts(
                review_db.database_path(f.root),
                target,
                {saved.run_id: requested},
                (),
                partial(capture_command_evidence, f.root),
            )
            with closing(sqlite3.connect(target)) as evidence:
                evidence.execute("BEGIN")
                cut = review_db.read_cut(
                    evidence, saved.run_id, review_db.cut_ids(evidence)[saved.run_id], requested
                )
                self.assertEqual(len(cut.command_evidence), 1)
                original = cast(
                    dict[str, Any],
                    graph_documents.read(
                        evidence,
                        "review-command-evidence",
                        next(iter(cut.command_evidence.values())),
                    ),
                )
                stream = original["streams"]["stdout_path"]
                self.assertTrue(stream["truncated"])
                self.assertEqual(stream["size"], EXCERPT_BYTES + 33)
                import base64

                self.assertEqual(base64.b64decode(stream["bytes"]), b"x" * EXCERPT_BYTES)

                # A detached producer can recompute a cut ID after omitting an original.
                # Consecutive state facts must still demand the settled command's receipt.
                row = next(item for item in cut.transitions if item.event == "reconcile-check")
                cut.transitions[row.revision - 1] = row.model_copy(update={"event": "note"})
                cut.command_evidence.clear()
                altered_id = graph_documents.write(evidence, "review-cut", cut.model_dump())
                with self.assertRaisesRegex(Invalid, "reconcile-check differs"):
                    review_db.read_cut(evidence, saved.run_id, altered_id, requested)

            source = review_db.database_path(f.root)
            rejected = f.root / "altered-review.sqlite3"
            for column, replacement in (
                ("event", "note"),
                ("command", "e" * 64),
                ("request_id", "unrelated"),
            ):
                with closing(sqlite3.connect(source)) as source_db:
                    original_row = source_db.execute(
                        f"SELECT {column} FROM process_transitions WHERE run_id=? AND revision=?",
                        (saved.run_id, row.revision),
                    ).fetchone()
                    assert original_row is not None
                    with source_db:
                        source_db.execute(
                            f"UPDATE process_transitions SET {column}=? WHERE run_id=? AND revision=?",
                            (replacement, saved.run_id, row.revision),
                        )
                    try:
                        with self.assertRaisesRegex(Invalid, "reconcile-check differs"):
                            review_db.project_cuts(
                                source,
                                rejected,
                                {saved.run_id: requested},
                                (),
                                partial(capture_command_evidence, f.root),
                            )
                        self.assertFalse(rejected.exists())
                    finally:
                        with source_db:
                            source_db.execute(
                                f"UPDATE process_transitions SET {column}=? WHERE run_id=? AND revision=?",
                                (original_row[0], saved.run_id, row.revision),
                            )
        collision = self.call(f, "check", "--run", run, "--id", check, "--request", "observed-stop")
        self.assertNotEqual(0, collision.returncode)
        self.assertFalse(
            json.loads(self.call(f, "status", "--run", run).stdout)["outstanding_checks"]
        )

        self.assertEqual(
            recovered.stdout,
            self.call(f, "check", "--run", run, "--id", check, "--request", "interruption").stdout,
        )
        self.assertEqual(
            "PASS",
            json.loads(
                self.call(f, "check", "--run", run, "--id", check, "--request", "retry-1").stdout
            )["status"],
        )
        self.assertEqual(
            0, self.call(f, "cancel", "--run", run, "--evidence", "Owner cancelled").returncode
        )
        self.assertEqual(0, self.call(f, "clean", "--run", run).returncode)

    @pytest.mark.level("integration")
    def test_interrupted_blocked_attempt_can_retry_and_completed_receipt_replays(self) -> None:
        f = self.fixture()
        f.manifest["additional_checks"][0]["execution"]["argv"] = ["missing-review-command"]
        f.rebind()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        self.assertEqual(0, self.call(f, "init", "--input", request, "--run", run).returncode)
        check = f.manifest["checks"][0]["id"]
        for req in ("attempt-a", "attempt-a", "attempt-b"):
            result = self.call(f, "check", "--run", run, "--id", check, "--request", req)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("BLOCKED", json.loads(result.stdout)["status"])
        self.assertEqual(2, len(self.history(f, run)["state"]["facts"]["checks"][check]))

    @pytest.mark.level("integration")
    def test_source_drift_requires_new_intake_and_retains_original_history(self) -> None:
        f = self.fixture()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        self.assertEqual(0, self.call(f, "init", "--input", request, "--run", run).returncode)
        original = self.history(f, run)["subject"]
        (f.root / f.path).write_text("changed")
        self.assertIn("source drift", self.call(f, "status", "--run", run).stderr)
        self.assertEqual(original, self.history(f, run)["subject"])
        self.assertNotEqual(0, self.call(f, "assignment", "--run", run, "--id", MAIN).returncode)

    def history(self, f: ProtocolFixture, run: str | Path) -> dict[str, Any]:
        result = self.call(f, "history", "--run", run)
        self.assertEqual(0, result.returncode, result.stderr)
        return dict(json.loads(result.stdout))

    def fixture(self, **options: Any) -> ProtocolFixture:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return ProtocolFixture(Path(temp.name), **options)

    def call(self, f: ProtocolFixture, *args: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*CLI, "review", "run", *args], cwd=f.root, text=True, capture_output=True, check=False
        )

    def action(self, f: ProtocolFixture, run: str | Path, *args: str) -> dict[str, Any]:
        result = self.call(f, args[0], "--run", run, *args[1:])
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(json.loads(result.stdout))

    def ready(self, f: ProtocolFixture, run: str | Path) -> None:
        self.prepare_reading(f, partial(self.action, f, run))

    def prepare_reading(self, f: ProtocolFixture, action: Callable[..., dict[str, Any]]) -> None:
        for check in f.manifest["checks"]:
            check_id = check["id"]
            receipt = action("check", "--id", check_id, "--request", "fixture:" + check_id)
            self.assertEqual((check_id, "PASS"), (receipt["tool_id"], receipt["status"]), receipt)
        assess(action, f.root / "route.json")

    def in_process_action(
        self, f: ProtocolFixture, run: str | Path, action: str, *args: str
    ) -> dict[str, Any]:
        result = invoke_cli(["review", "run", action, "--run", str(run), *args], cwd=f.root)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stderr)
        return dict(json.loads(result.stdout))

    def submit_main(
        self,
        f: ProtocolFixture,
        run: str | Path,
        reports: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        packet = self.action(f, run, "assignment", "--id", MAIN)
        worker = (
            "--id",
            MAIN,
            "--dispatch",
            packet["dispatch"],
            "--handle",
            "fixture-" + packet["dispatch"],
        )
        self.action(f, run, "bind", *worker)
        path = f.root / "reviewer-output.json"
        write_json(path, {"reports": [{**item, **identity(packet)} for item in reports]})
        return self.action(f, run, "submit", *worker, "--input", str(path)), worker

    @pytest.mark.level("integration")
    def test_changed_check_input_requires_new_subject_and_fresh_main_ticket(self) -> None:
        f = self.fixture()
        request = f.root / "request.json"
        inp = f.root / "command-input.txt"
        inp.write_text("before", encoding="utf-8")
        f.manifest["additional_checks"][0]["execution"]["inputs"] = [inp.name]
        f.rebind()
        write_json(request, f.manifest)

        def ticket(run: str) -> str:
            self.in_process_action(f, run, "init", "--input", str(request))
            self.prepare_reading(f, partial(self.in_process_action, f, run))
            return str(self.action(f, run, "assignment", "--id", MAIN)["dispatch"])

        first = ticket("first")
        inp.write_text("after", encoding="utf-8")
        drift = self.call(f, "status", "--run", "first")
        self.assertNotEqual(0, drift.returncode)
        self.assertIn("source drift", drift.stderr)
        second = ticket("second")
        self.assertNotEqual(first, second)
        worker = ("--id", MAIN, "--handle", "main-worker", "--dispatch", second)
        self.action(f, "second", "bind", *worker)
        self.action(f, "second", "lost", *worker, "--evidence", "adapter timeout")
        self.assertEqual(second, self.action(f, "second", "assignment", "--id", MAIN)["dispatch"])
        denied = self.call(f, "history", "--run", "second", *worker)
        self.assertNotEqual(0, denied.returncode)
        self.assertIn("The worker ticket permits only its own packet", denied.stderr)
        self.action(f, "second", "stopped", *worker, "--evidence", "adapter confirmed stopped")
        retry = self.action(f, "second", "assignment", "--id", MAIN)
        self.assertNotEqual(second, retry["dispatch"])
        self.assertEqual({MAIN}, self.history(f, "second")["state"]["attempts"].keys())

    @pytest.mark.level("integration")
    def test_status_validates_policy_once_and_detects_subsequent_source_drift(self) -> None:
        from factory.project.profile_io import validate_snapshot
        from factory.review import review_run, subject
        from factory.review.protocol import contracts as review_contracts

        f = self.fixture()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        with chdir(f.root):
            review_run.initialize(request, run)
            with (
                patch.object(
                    review_contracts, "validate_snapshot", wraps=review_contracts.validate_snapshot
                ) as contract,
                patch(
                    "factory.review.protocol.plan.validate_snapshot", wraps=validate_snapshot
                ) as plan,
            ):
                saved = review_run.record(run)
                manifest = subject.fresh(saved.subject)
                review_run.inspect(saved, manifest)
                self.assertEqual(1, contract.call_count + plan.call_count)
            (f.root / f.path).write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "source drift"):
                subject.fresh(saved.subject)

    @pytest.mark.level("integration")
    def test_standalone_resume_requires_current_grouping_pin_shape(self) -> None:
        from factory.review import review_run, subject
        from factory.runtime.workflow_config import factory_without_grouping
        from tests.fixture_bundle import ROOT as fixture

        f = self.fixture()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        with chdir(f.root):
            review_run.initialize(request, run)
            saved = review_run.record(run).subject
            config_file = f.root / "factory-for-resume.yaml"
            raw = (fixture / "factory.yaml").read_bytes()
            self.assertNotIn(b"\nreview:", raw)
            self.assertTrue(raw.endswith(b"\n"))
            config_file.write_bytes(raw)
            pin = factory_without_grouping(config_file)
            # Bind the captured fixture to an isolated copy of the factory source.
            saved.update(factory_config=str(config_file), factory_without_grouping=pin)
            saved["files"].update(subject.hashes([str(config_file)]))
            expected = subject.fresh(saved)
            config_file.write_bytes(
                raw
                + b"review:\n  grouping:\n    max_changed_lines: 5000\n    max_files_per_group: 15\n"
            )
            self.assertEqual(subject.fresh(saved), expected)

            retired = {**saved, "factory_without_grouping": pin["values"]}
            for content in (config_file.read_bytes(), raw):
                config_file.write_bytes(content)
                with self.subTest(changed=content != raw):
                    with self.assertRaisesRegex(
                        ValueError, "Invalid accepted Review grouping source"
                    ):
                        subject.fresh(retired)

    @pytest.mark.level("integration")
    def test_three_directions_cover_intent_under_acceptance(self) -> None:
        f = self.fixture()
        names = {a["name"]: a["criteria"] for a in f.manifest["assignments"]}
        self.assertEqual(set(names), {"ArchitectureReviewer", "CodeReviewer", "AcceptanceReviewer"})
        self.assertIn("SYS-INTENT", names["AcceptanceReviewer"])
        self.assertNotIn("SYS-INTENT", names["ArchitectureReviewer"])
        f.manifest["assignments"][2]["criteria"].remove("SYS-INTENT")
        with self.assertRaisesRegex(ValueError, "assignments"):
            validate_plan(f.manifest)

    @pytest.mark.level("integration")
    def test_main_assignment_preserves_accepted_context(self) -> None:
        from factory.project.profile_io import sha
        from factory.project.profile_rules import document_paths, select_rules
        from tests.fixture_bundle import ROOT as fixture

        f = self.fixture()
        policy = load_profile(fixture / "project/project.yaml")
        paths = {"AGENTS.md"}
        for rule in select_rules(
            policy["data"], process="code-review", audience="worker", role="reviewer"
        ):
            if "file" not in rule:
                paths.update(document_paths(policy["data"], rule))
        content = "Accepted baseline documentation."
        f.manifest["project_policy"] = snapshot(
            policy,
            source="fixture baseline",
            documents={
                path: {"content": content, "sha256": sha(content.encode())} for path in paths
            },
        )
        f.rebind()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        created = self.call(f, "init", "--input", request, "--run", run)
        self.assertEqual(0, created.returncode, created.stderr)
        self.prepare_reading(f, partial(self.in_process_action, f, run))
        packet = self.action(f, run, "assignment", "--id", MAIN)
        self.assertEqual(f.manifest["target"], packet["target"])
        self.assertEqual(f.manifest["context"], packet["context"])
        self.assertEqual(
            content,
            next(row["content"] for row in packet["worker_rules"] if row["source"] == "AGENTS.md"),
        )
        self.assertNotIn("documents", packet["project_policy"])
        self.assertNotIn("contents", packet["project_policy"])
        self.assertEqual(
            {"system-design": 2, "runtime-safety": 3, "verification-quality": 4},
            {lens: len(criteria) for lens, criteria in packet["directions"].items()},
        )

    @pytest.mark.level("integration")
    def test_main_packet_keeps_each_project_question_in_its_direction(self) -> None:
        from factory.project.profile_io import sha
        from factory.project.profile_rules import document_paths, select_rules
        from tests.fixture_bundle import ROOT as fixture

        f = self.fixture()
        project = f.root / ".factory/project"
        shutil.copytree(fixture / "project", project)
        gate = project / "gates/skills/code-review.yaml"
        gate.write_text(
            yaml.safe_dump(
                {
                    "gates": [
                        {
                            "id": "review-ready",
                            "at": ["implement.review", "code-review.complete"],
                            "criteria": [
                                {
                                    "id": "PROJECT-" + str(i),
                                    "lens": lens,
                                    "question": "Check " + lens,
                                }
                                for i, lens in enumerate(
                                    ("system-design", "runtime-safety", "verification-quality")
                                )
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        policy = load_profile(project / "project.yaml")
        paths = {"AGENTS.md"}
        for rule in select_rules(
            policy["data"], process="code-review", audience="worker", role="reviewer"
        ):
            if "file" not in rule:
                paths.update(document_paths(policy["data"], rule))
        content = "Accepted baseline documentation."
        f.manifest["project_policy"] = snapshot(
            policy,
            source="fixture",
            documents={
                path: {"content": content, "sha256": sha(content.encode())} for path in paths
            },
        )
        f.rebind()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        created = self.call(f, "init", "--input", request, "--run", run)
        self.assertEqual(0, created.returncode, created.stderr)
        self.prepare_reading(f, partial(self.in_process_action, f, run))
        packet = self.action(f, run, "assignment", "--id", MAIN)
        for i, (lens, count) in enumerate(
            (("system-design", 3), ("runtime-safety", 4), ("verification-quality", 5))
        ):
            project_id = "PROJECT-" + str(i)
            self.assertEqual(count, len(packet["directions"][lens]))
            self.assertEqual("Check " + lens, packet["directions"][lens][project_id])
            self.assertEqual(1, sum(project_id in group for group in packet["directions"].values()))

    @pytest.mark.level("integration")
    def test_configured_reviewer_profile_packages_all_directions(self) -> None:
        from factory.project.profile_io import sha
        from factory.project.profile_rules import document_paths, select_rules
        from factory.project.review_definition import CORE_CRITERIA
        from factory.review.review_run import initialize
        from tests.fixture_bundle import ROOT as fixture

        directions = {
            lens: {key: question for key, owner, question in CORE_CRITERIA if owner == lens}
            for lens in ("system-design", "runtime-safety", "verification-quality")
        }
        for names, default in [
            (["local-review"], None),
            (["reviewer"], None),
            (["reviewer", "local-review"], "local-review"),
        ]:
            with self.subTest(profiles=names, default=default):
                f = self.fixture()
                bundle = f.root / ".factory"
                shutil.copytree(fixture, bundle, dirs_exist_ok=True)
                config_path = bundle / "factory.yaml"
                settings = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                group = settings["agent_workers"]["reviewer"]
                profile = {"model": group.pop("model")}
                group["profiles"] = {name: deepcopy(profile) for name in names}
                if default:
                    group["default_profile"] = default
                config_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
                policy = load_profile(bundle / "project/project.yaml")
                paths = {"AGENTS.md"}
                for rule in select_rules(
                    policy["data"], process="code-review", audience="worker", role="reviewer"
                ):
                    if "file" not in rule:
                        paths.update(document_paths(policy["data"], rule))
                content = "Accepted baseline documentation."
                f.manifest["project_policy"] = snapshot(
                    policy,
                    source="fixture baseline",
                    documents={
                        path: {"content": content, "sha256": sha(content.encode())}
                        for path in paths
                    },
                )
                request, run = f.root / "request.json", f.root / "run"
                write_json(request, f.manifest)
                with patch("factory.review.review_run.FACTORY_ROOT", bundle), chdir(f.root):
                    initialize(request, run)
                expected = default or names[0]
                manifest = self.history(f, run)["subject"]["manifest"]
                self.assertEqual(
                    [(lens, expected, sorted(questions)) for lens, questions in directions.items()],
                    [(a["id"], a["profile"], a["criteria"]) for a in manifest["assignments"]],
                )
                self.prepare_reading(f, partial(self.in_process_action, f, run))
                packet = self.action(f, run, "assignment", "--id", MAIN)
                self.assertEqual(expected, packet["profile"])
                self.assertEqual(directions, packet["directions"])

                wrong_hash = deepcopy(manifest)
                wrong_hash["project_policy"]["sha256"] = "0" * 64
                with self.assertRaisesRegex(ValueError, "project_policy hash mismatch"):
                    validate_plan(wrong_hash)
                substituted = deepcopy(manifest)
                substituted["assignments"][1]["profile"] = "substituted-reviewer"
                with self.assertRaisesRegex(ValueError, "missing/changed mandatory assignments"):
                    validate_plan(substituted)

    @pytest.mark.level("integration")
    def test_project_commands_and_criteria_extend_without_orchestrator_changes(self) -> None:
        f = self.fixture()
        profile = f.root / "project.yaml"
        profile.write_text("""id: fixture
rules: {}
gates:
- id: review-command
  at: [code-review.complete]
  checks:
  - id: custom-check
    level: slice
    kind: tests
    method: project check
    execution: {argv: [check], cwd: '.', timeout_seconds: 10, inputs: []}
- id: review-criteria
  at: [code-review.complete]
  criteria:
  - {id: CUSTOM, lens: runtime-safety, question: "Is the project invariant preserved?"}
""")
        f.manifest["project_policy"] = snapshot(load_profile(profile), source="fixture")
        f.manifest.pop("policy_decisions")
        m = prepare(f.manifest)
        self.assertIn("CUSTOM", m["assignments"][1]["criteria"])
        self.assertIn("custom-check", [c["id"] for c in m["checks"]])
        m["checks"] = [c for c in m["checks"] if c["id"] != "custom-check"]
        with self.assertRaisesRegex(ValueError, "mandatory commands"):
            validate_plan(m)

    @pytest.mark.level("integration")
    def test_command_substitution_and_waiver_block(self) -> None:
        f = self.fixture()
        f.tools[0]["commands"][0]["argv"] = ["fake"]
        _, result, _ = f.execute()
        self.assertEqual("INCOMPLETE", result["pipeline_status"])
        self.assertIn("command differs from pinned plan", " ".join(result["errors"]))
        f.tools[0] = {
            **identity(f.manifest),
            "tool_id": "static",
            "status": "NOT_APPLICABLE",
            "reason": "skip",
            "commands": [],
        }
        _, result, _ = f.execute()
        self.assertEqual("INCOMPLETE", result["pipeline_status"])
        self.assertIn("planned command cannot be waived", " ".join(result["errors"]))

    @pytest.mark.level("integration")
    def test_no_commands_valid_with_explanation(self) -> None:
        f = self.fixture()
        f.manifest["additional_checks"] = []
        f.tools = []
        f.rebind()
        _, result, _ = f.execute()
        self.assertEqual("COMPLETE", result["pipeline_status"], result["errors"])
        self.assertEqual({}, result["tool_statuses"])

    @pytest.mark.level("integration")
    def test_unknown_requirements_do_not_erase_valid_findings(self) -> None:
        f = self.fixture()
        f.manifest["context"]["requirements"] = []
        f.manifest["context"]["limitations"] = ["Incident expected result unavailable"]
        f.rebind()
        f.add_finding(severity="high")
        f.qa["code_verdict"] = "NEEDS_WORK"
        _, result, _ = f.execute()
        self.assertEqual("INCOMPLETE", result["pipeline_status"])
        self.assertEqual(1, len(result["findings"]))
        self.assertIn("SYS-INTENT", " ".join(result["errors"]))

    @pytest.mark.level("integration")
    def test_pr_body_is_required_but_may_be_empty(self) -> None:
        f = self.fixture(mode="pr")
        self.assertEqual("", prepare(f.manifest)["context"]["pr"]["body"])
        del f.manifest["context"]["pr"]["body"]
        with self.assertRaisesRegex(ValueError, "pr.body"):
            prepare(f.manifest)
        f.manifest["context"]["pr"] = None
        with self.assertRaisesRegex(ValueError, "PR title/body"):
            prepare(f.manifest)

    @pytest.mark.level("integration")
    def test_context_changes_invalidate_identity(self) -> None:
        f = self.fixture()
        f.manifest["context"]["sources"][0]["content"] = "Different task"
        self.assertIn("manifest: scope_hash mismatch", validate_manifest(f.manifest))

    @pytest.mark.level("integration")
    def test_missing_requirement_has_no_fake_diff_location(self) -> None:
        f = self.fixture()
        content = (f.root / f.path).read_text()
        f.manifest["source_evidence"] = {
            f.path: {"content": content, "sha256": hashlib.sha256(content.encode()).hexdigest()}
        }
        f.rebind()
        finding = f.add_finding(lens="verification-quality", gate_id="SYS-INTENT", severity="high")
        finding.update(
            kind="missing-requirement",
            path=None,
            line=None,
            investigation="Inspected service and found no requested branch",
            evidence=[
                {"kind": "requirement", "requirement_id": "AC1"},
                {"kind": "inspection", "path": f.path, "line": 1},
            ],
        )
        f.qa["code_verdict"] = "NEEDS_WORK"
        _, result, report = f.execute()
        self.assertEqual("COMPLETE", result["pipeline_status"], result["errors"])
        self.assertIn("unimplemented requirement", report)
        finding["evidence"].pop()
        _, result, _ = f.execute()
        self.assertEqual("INCOMPLETE", result["pipeline_status"])

    @pytest.mark.level("integration")
    def test_missing_requirement_accepts_omitted_location_with_source_evidence(self) -> None:
        f = self.fixture()
        finding = f.add_finding(lens="verification-quality", gate_id="SYS-INTENT", severity="high")
        finding.update(
            kind="missing-requirement",
            investigation="Inspected changed source and found no requested branch",
            evidence=[
                {"kind": "requirement", "requirement_id": "AC1"},
                {"kind": "source", "path": f.path, "line": 1, "side": "new"},
            ],
        )
        del finding["path"]
        del finding["line"]
        f.qa["code_verdict"] = "NEEDS_WORK"
        process, result, _ = f.execute()
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertEqual("COMPLETE", result["pipeline_status"], result["errors"])
        self.assertNotIn("path", result["findings"][0])
        self.assertNotIn("line", result["findings"][0])

    @pytest.mark.level("integration")
    def test_free_discovery_needs_no_registry_and_no_auto_merge(self) -> None:
        f = self.fixture()
        a = f.add_finding()
        a["gate_id"] = None
        b = deepcopy(a)
        b["finding_id"] = "RUN-2"
        f.lenses[1]["findings"].append(b)
        for gate in f.lenses[1]["gates"]:
            gate["status"] = "PASS"
        f.qa["code_verdict"] = "NEEDS_WORK"
        _, result, _ = f.execute()
        self.assertEqual("COMPLETE", result["pipeline_status"], result["errors"])
        self.assertEqual(2, len(result["findings"]))

    @pytest.mark.level("integration")
    def test_lifecycle_runs_commands_preserves_results_and_rejects_drift(self) -> None:
        from tests.factory.runtime.workflow_fixture import WorkflowFixture

        execution = WorkflowFixture(self.addCleanup, programmatic=True)
        previous = execution.init()
        f = ProtocolFixture(execution.root)
        request = f.root / "request.json"
        write_json(request, f.manifest)
        run = f.root / "run"
        result = self.call(f, "init", "--input", str(request), "--run", str(run))
        self.assertEqual(0, result.returncode, result.stderr)
        self.ready(f, run)
        submitted, worker = self.submit_main(f, run, f.lenses)
        self.assertEqual("COMPLETE", submitted["status"], submitted["errors"])
        duplicate = self.call(
            f, "submit", "--run", run, *worker, "--input", f.root / "reviewer-output.json"
        )
        self.assertNotEqual(0, duplicate.returncode)
        qa = f.root / "qa.json"
        write_json(qa, {**f.qa, **identity(self.history(f, run)["subject"]["manifest"])})
        result = self.call(f, "finish", "--input", str(qa), "--run", str(run))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("COMPLETE", json.loads(result.stdout)["pipeline_status"])
        self.assertEqual(previous, execution.ledger.read())
        self.assertIn("APPROVE", self.call(f, "report", "--run", run).stdout)
        self.assertEqual(0, self.call(f, "clean", "--run", run).returncode)
        self.assertEqual("completed", self.history(f, run)["state"]["terminal"])
        (f.root / f.path).write_text("changed")
        result = self.call(f, "status", "--run", str(run))
        self.assertIn("drift", result.stderr)

    @pytest.mark.level("integration")
    def test_recovery_limit_and_independent_run_directories(self) -> None:
        f = self.fixture()
        request = f.root / "request.json"
        write_json(request, f.manifest)
        for name in ["first", "second"]:
            result = self.call(f, "init", "--input", str(request), "--run", str(f.root / name))
            self.assertEqual(0, result.returncode, result.stderr)
        first, second = f.root / "first", f.root / "second"
        self.ready(f, first)
        incomplete = deepcopy(f.lenses)
        incomplete[0]["gates"].pop()
        for _ in range(2):
            submitted, _ = self.submit_main(f, first, incomplete)
            self.assertEqual("INCOMPLETE", submitted["status"])
        exhausted = self.call(f, "assignment", "--id", MAIN, "--run", first)
        self.assertNotEqual(0, exhausted.returncode)
        self.assertIn("budget exhausted", exhausted.stderr)
        untouched = self.history(f, second)["state"]
        self.assertNotIn("reports", untouched["facts"])
        self.assertEqual({}, untouched["attempts"])

    @pytest.mark.level("integration")
    def test_prefix_related_check_ids_have_independent_lifecycle_and_budget(self) -> None:
        f = self.fixture()

        def check(
            identifier: str, argv: list[str], after: list[str] | None = None
        ) -> dict[str, Any]:
            return {
                "id": identifier,
                "method": "fixture command",
                "after": after or [],
                "execution": {"argv": argv, "cwd": ".", "timeout_seconds": 10},
            }

        f.manifest["additional_checks"] = [
            check("lint", [sys.executable, "-c", "pass"]),
            check("lint-1", [sys.executable, "-c", "pass"]),
            check("lint-extra", ["fixture-command-that-does-not-exist"]),
            check("dependent", [sys.executable, "-c", "pass"], ["lint"]),
        ]
        f.rebind()
        request, run = f.root / "request.json", f.root / "run"
        write_json(request, f.manifest)
        self.assertEqual(0, self.call(f, "init", "--input", request, "--run", run).returncode)
        for _ in range(2):
            result = self.call(f, "check", "--id", "lint-extra", "--run", run)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("BLOCKED", json.loads(result.stdout)["status"])
        exhausted = self.call(f, "check", "--id", "lint-extra", "--run", run)
        self.assertIn("recovery exhausted", exhausted.stderr)
        self.assertEqual(0, self.call(f, "check", "--id", "lint-1", "--run", run).returncode)
        status = json.loads(self.call(f, "status", "--run", run).stdout)
        self.assertEqual("PENDING", status["checks"]["lint"])
        self.assertEqual("PASS", status["checks"]["lint-1"])
        blocked = self.call(f, "check", "--id", "dependent", "--run", run)
        self.assertIn("dependency", blocked.stderr)
        self.assertEqual(0, self.call(f, "check", "--id", "lint", "--run", run).returncode)
        self.assertEqual(0, self.call(f, "check", "--id", "dependent", "--run", run).returncode)
        checks = self.history(f, run)["state"]["facts"]["checks"]
        self.assertEqual((1, 1), (len(checks["lint"]), len(checks["lint-1"])))

    @pytest.mark.level("integration")
    def test_command_dependency_and_mutating_command_cannot_complete(self) -> None:
        f = self.fixture()
        f.manifest["additional_checks"] = [
            {
                "id": "first",
                "method": "prepare evidence",
                "execution": {
                    "argv": [sys.executable, "-c", "pass"],
                    "cwd": ".",
                    "timeout_seconds": 10,
                },
            },
            {
                "id": "second",
                "method": "dependent evidence",
                "after": ["first"],
                "execution": {
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; Path('lib/sample.dart').write_text('mutated')",
                    ],
                    "cwd": ".",
                    "timeout_seconds": 10,
                },
            },
        ]
        f.rebind()
        request = f.root / "request.json"
        write_json(request, f.manifest)
        run = f.root / "run"
        self.assertEqual(
            0, self.call(f, "init", "--input", str(request), "--run", str(run)).returncode
        )
        result = self.call(f, "check", "--id", "second", "--run", str(run))
        self.assertIn("dependency", result.stderr)
        self.assertEqual(0, self.call(f, "check", "--id", "first", "--run", str(run)).returncode)
        candidate = f.root / f.path
        before = candidate.read_bytes()
        result = self.call(f, "check", "--id", "second", "--run", str(run))
        if sys.platform == "darwin":
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("FAIL", json.loads(result.stdout)["status"])
            self.assertEqual(before, candidate.read_bytes())
            [receipt] = self.history(f, run)["state"]["facts"]["checks"]["second"]
            self.assertEqual("FAIL", receipt["status"])
            self.assertGreater(receipt["commands"][0]["exit_code"], 0)
            stderr_logs = ReviewCommandProbe(f.root).logs.rglob("stderr.log")
            self.assertTrue(any("PermissionError" in log.read_text() for log in stderr_logs))
        else:
            self.assertIn("drift", result.stderr)
            [receipt] = self.history(f, run)["state"]["facts"]["checks"]["second"]
            self.assertEqual("BLOCKED", receipt["status"])
        refused = self.call(f, "assignment", "--id", MAIN, "--run", str(run))
        self.assertNotEqual(0, refused.returncode)

    @pytest.mark.level("integration")
    def test_changed_core_definition_and_unknown_dependency_block(self) -> None:
        f = self.fixture()
        f.manifest["core_criteria"][0][2] = "Weakened question"
        with self.assertRaisesRegex(ValueError, "core criteria"):
            validate_plan(f.manifest)
        check = f.manifest["additional_checks"][0]
        check["after"] = ["not-selected"]
        with self.assertRaisesRegex(ValueError, f"dependency for {check['id']}: not-selected"):
            prepare(f.manifest)

    @pytest.mark.level("integration")
    def test_required_red_check_publishes_partial_receipt_before_reviewer(self) -> None:
        f = self.fixture()
        failed = f.manifest["additional_checks"][0]
        failed["execution"]["argv"] = [sys.executable, "-c", "raise SystemExit(7)"]
        f.rebind()
        request = f.root / "red-check.json"
        write_json(request, f.manifest)
        run = self.action(f, "required-red", "init", "--input", str(request))["run_id"]
        receipt = self.action(f, run, "check", "--id", failed["id"], "--request", "required-red")
        self.assertEqual("FAIL", receipt["status"])
        self.assertEqual(7, receipt["commands"][0]["exit_code"])
        self.assertNotEqual(0, self.call(f, "decision-packet", "--run", run).returncode)
        self.assertNotEqual(0, self.call(f, "assignment", "--run", run, "--id", MAIN).returncode)
        published = self.action(f, run, "report")["result"]
        self.assertEqual("5", published["schema_version"])
        self.assertEqual("INCOMPLETE", published["pipeline_status"])
        self.assertIsNone(published["code_verdict"])
        self.assertNotIn("done_signal", published)
        self.assertEqual("check_failed", published["stop_reason"])
        self.assertEqual("diagnose_failure", published["next_action"])
        self.assertEqual(receipt, published["check_receipts"][failed["id"]])
        self.assertEqual({}, self.history(f, run)["state"]["attempts"])

    @pytest.mark.level("integration")
    def test_malformed_command_result_preserves_other_findings(self) -> None:
        f = self.fixture()
        f.add_finding(severity="high")
        f.qa["code_verdict"] = "NEEDS_WORK"
        f.tools[0]["commands"] = [None]
        _, result, _ = f.execute()
        self.assertEqual("INCOMPLETE", result["pipeline_status"])
        self.assertEqual(1, len(result["findings"]))

    @pytest.mark.level("integration")
    def test_feature_evidence_uses_the_pinned_link_object(self) -> None:
        from factory.review.protocol.diff import load_diff_context
        from factory.review.protocol.evidence import validate_evidence

        f = self.fixture()
        path = f.root / f.path
        sample = path.parent / "fixture-text.md"
        sample.write_text("first line\nsecond line\n")
        path.unlink()
        path.symlink_to(sample.name)
        f.manifest["source_sha256"] = {f.path: hashlib.sha256(sample.name.encode()).hexdigest()}
        with chdir(f.root):
            diff, errors = load_diff_context(f.manifest)
            self.assertEqual(errors, [])
            self.assertTrue(diff["feature_sources_valid"])
            for item in (
                {"kind": "source", "path": f.path, "side": "new", "line": 2},
                {"kind": "source", "path": f.path, "side": "new", "line": 1, "quote": "first line"},
                {"kind": "binary", "path": f.path},
            ):
                self.assertFalse(validate_evidence(item, f.manifest, diff, {})[0])
            self.assertTrue(
                validate_evidence(
                    {
                        "kind": "source",
                        "path": f.path,
                        "side": "new",
                        "line": 1,
                        "quote": sample.name,
                    },
                    f.manifest,
                    diff,
                    {},
                )[0]
            )

    @pytest.mark.level("integration")
    def test_quote_retry_keeps_the_original_id_and_cited_coverage(self) -> None:
        f = self.fixture()
        citation = {
            "kind": "source",
            "path": f.path,
            "side": "new",
            "line": 2,
            "quote": "int value = 1;",
        }
        f.add_finding(severity="high", evidence=citation)
        f.lenses[1]["findings"][0]["evidence"].append({**citation, "kind": "inspection"})
        request, run = f.root / "request.json", "quote-retry"
        write_json(request, f.manifest)
        created = self.action(f, run, "init", "--input", str(request))
        self.prepare_reading(f, partial(self.in_process_action, f, run))
        first, _ = self.submit_main(f, run, f.lenses)
        self.assertEqual("INCOMPLETE", first["status"])
        clarify = "Clarify the citation for finding RUN-1 in runtime-safety"
        self.assertIn(clarify, first["errors"])
        memory = f.root / ".factory/memory"
        backup = tempfile.TemporaryDirectory()
        self.addCleanup(backup.cleanup)
        checkpoint = Path(backup.name) / "memory"
        shutil.copytree(memory, checkpoint)
        corrected = deepcopy(f.lenses)
        finding = corrected[1]["findings"][0]
        finding["line"] = 1
        for item in finding["evidence"]:
            item["line"] = 1
        stripped = deepcopy(corrected)
        del stripped[1]["findings"][0]["evidence"][0]["quote"]
        other = next(report for report in stripped if report["lens"] == "verification-quality")
        other_gate = next(gate for gate in other["gates"] if gate["gate_id"] == "VER-COVERAGE")
        other_gate["status"] = "FINDING"
        other["findings"].append({**deepcopy(finding), "gate_id": "VER-COVERAGE"})
        retried, _ = self.submit_main(f, run, stripped)
        self.assertEqual("INCOMPLETE", retried["status"])
        self.assertEqual([clarify], retried["errors"])
        rejected = self.history(f, run)
        self.assertEqual(created["run_id"], rejected["run_id"])
        rejected_facts = rejected["state"]["facts"]
        self.assertEqual(
            {"runtime-safety": {"RUN-1": {"source": 1, "inspection": 1}}},
            rejected_facts["citation_corrections"],
        )
        shutil.rmtree(memory)
        shutil.copytree(checkpoint, memory)
        published, _ = self.submit_main(f, run, corrected)
        self.assertEqual("COMPLETE", published["status"])
        self.assertEqual([], published["errors"])
        status = self.action(f, run, "status")
        self.assertEqual("COMPLETE", status["reviewers"]["runtime-safety"]["status"])
        qa = f.root / "qa-quote.json"
        history = self.history(f, run)
        self.assertEqual(rejected["run_id"], history["run_id"])
        self.assertEqual(rejected_facts["checks"], history["state"]["facts"]["checks"])
        self.assertEqual({}, history["state"]["facts"]["citation_corrections"])
        manifest = history["subject"]["manifest"]
        write_json(qa, {**identity(manifest), "code_verdict": "NEEDS_WORK"})
        result = self.action(f, run, "finish", "--input", str(qa))
        self.assertEqual("COMPLETE", result["pipeline_status"], result["errors"])
        self.assertEqual(["RUN-1"], [item["finding_id"] for item in result["findings"]])
        self.assertEqual("cited", result["file_coverage"][f.path][0]["status"])

    @pytest.mark.level("integration")
    def test_public_receipts_preserve_source_and_check_mapping_keys(self) -> None:
        f = self.fixture(path="raw_log")
        f.manifest["additional_checks"][0]["id"] = "log_path"
        f.rebind()
        request, run = f.root / "intake.json", "named-source-and-command"
        write_json(request, f.manifest)
        self.action(f, run, "init", "--input", str(request))
        self.ready(f, run)
        status = self.action(f, run, "status")
        self.assertEqual("PASS", status["checks"]["log_path"])
        history = self.history(f, run)
        record = history["state"]["facts"]["checks"]["log_path"][-1]
        self.assertNotIn("stdout_path", record["commands"][0])
        self.assertNotIn("stdout_excerpt", record["commands"][0])
        event = next(
            item
            for item in history["events"]
            if item["event"] == "check" and item["result"]["tool_id"] == "log_path"
        )
        self.assertEqual(record, event["result"])
        self.assertIn("raw_log", history["subject"]["manifest"]["source_sha256"])
        self.submit_main(f, run, f.lenses)
        qa = f.root / "qa.json"
        write_json(qa, {**f.qa, **identity(history["subject"]["manifest"])})
        result = self.action(f, run, "finish", "--input", str(qa))
        self.assertEqual("COMPLETE", result["pipeline_status"])
        self.assertIn("raw_log", result["file_coverage"])

    @pytest.mark.level("integration")
    def test_retry_cannot_erase_valid_findings_from_incomplete_attempt(self) -> None:
        f = self.fixture()
        f.add_finding(severity="high")
        request = f.root / "request.json"
        write_json(request, f.manifest)
        run = f.root / "run"
        self.assertEqual(
            0, self.call(f, "init", "--input", str(request), "--run", str(run)).returncode
        )
        self.ready(f, run)
        first = deepcopy(f.lenses)
        first[1]["gates"].pop()
        result, _ = self.submit_main(f, run, first)
        self.assertEqual("INCOMPLETE", result["status"])
        second = deepcopy(f.lenses)
        second[1]["findings"] = []
        for gate in second[1]["gates"]:
            gate["status"] = "PASS"
        retried, _ = self.submit_main(f, run, second)
        self.assertEqual("COMPLETE", retried["status"], retried["errors"])
        history = self.history(f, run)
        original = history["state"]["facts"]["reports"]["runtime-safety"][0]
        self.assertEqual("RUN-1", original["findings"][0]["finding_id"])
        qa = f.root / "qa-first-finding.json"
        write_json(
            qa,
            {
                **identity(history["subject"]["manifest"]),
                "code_verdict": "NEEDS_WORK",
            },
        )
        published = self.action(f, run, "finish", "--input", str(qa))
        self.assertEqual("COMPLETE", published["pipeline_status"], published["errors"])
        self.assertEqual(["RUN-1"], [finding["finding_id"] for finding in published["findings"]])


@pytest.mark.level("integration")
def test_required_baseline_primary_uses_the_original_bound_report(tmp_path: Path) -> None:
    from factory.review.command_execution import _directory, capture_command_evidence
    from factory.review.retained_evidence import BaselinePrimary, verify_baseline_primary
    from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity

    receipt: dict[str, Any] = {
        "review_id": "code-review-" + "a" * 28,
        "snapshot_id": "b" * 64,
        "candidate_attempt_id": "c" * 64,
        "baseline_attempt_id": "d" * 64,
        "baseline_stage_id": "e" * 64,
    }
    directory = _directory(tmp_path, receipt, receipt["candidate_attempt_id"])
    directory.mkdir(parents=True)
    journal = directory / "baseline-comparison.json"
    report = journal.with_suffix(".factory-check") / "result.json"
    report.parent.mkdir()
    raw = b'{"source":"required original checker result"}'
    report.write_bytes(raw)
    receipt["baseline_provenance"] = {"report_path": str(report), "report_sha256": digest(raw)}
    atomic_json(journal, {"result": receipt, "sha256": graph_identity(receipt)})
    original = BaselinePrimary(report, digest(raw), {**receipt, "report_ref": {"version": 2}})
    key = receipt["baseline_stage_id"]
    protected = capture_command_evidence(tmp_path, [], {key: original})
    verify_baseline_primary(original, protected[key])
    report.write_bytes(b"changed checker report")
    with pytest.raises(Invalid, match="Original Review command bytes differ"):
        capture_command_evidence(tmp_path, [], {key: original})
    report.unlink()
    with pytest.raises(FileNotFoundError):
        capture_command_evidence(tmp_path, [], {key: original})
    verify_baseline_primary(original, protected[key])


@pytest.mark.level("integration")
def test_retained_retry_shares_the_original_physical_stage() -> None:
    from factory.review import command_execution
    from factory.review.retained_evidence import original_stages
    from factory.review.run_tool_checks import run_command
    from tests.factory.review.test_cycle_checks import fixture

    with fixture() as f:

        def interrupt(*args: Any, **kwargs: Any) -> Any:
            result = run_command(*args, **kwargs)
            if f.commands.runs() == ["format", "unit"]:
                raise RuntimeError("lost after second command returned")
            return result

        with patch.object(command_execution, "run_command", side_effect=interrupt):
            with pytest.raises(RuntimeError, match="lost after second command returned"):
                f.run("check", "first")
        first = command_execution.reconcile(
            f.root, f.manifest, "check", "first", stopped="Observed the original process stop"
        )
        assert first is not None
        second = f.run("check", "retry", prior=first)
        shared = second["stages"][0]
        assert shared["reused_from"] == first["stages"][0]["execution_id"]
        expected = original_stages([first, second])
        captured = command_execution.capture_command_evidence(f.root, [first, second], {})
        assert expected.keys() == captured.keys()
        assert len(captured) == 3
        assert shared["execution_id"] not in captured
        assert f.commands.runs() == ["format", "unit", "unit"]


@pytest.mark.level("unit")
def test_baseline_diagnosis_must_match_the_state_append_and_command() -> None:
    from factory.processes.records import ProcessRun, ProcessState, command_identity
    from factory.review.report_versions import versioned_report
    from factory.review.retained_evidence import command_facts, transition_evidence
    from factory.runtime.workflow_core import Invalid

    review = "code-review-" + "a" * 28
    snapshot = "b" * 64
    attempt = "c" * 64
    receipt = {
        "schema_version": "5",
        "review_id": review,
        "mode": "feature",
        "base_sha": None,
        "head_sha": "e" * 40,
        "scope_hash": "d" * 64,
        "snapshot_id": snapshot,
        "tool_id": "verify",
        "attempt_id": attempt,
        "status": "FAIL",
        "commands": [
            {
                "argv": ["fixture"],
                "cwd": ".",
                "timeout_seconds": 5,
                "exit_code": 1,
                "stdout_truncated": False,
                "stderr_truncated": False,
            }
        ],
    }
    run = ProcessRun(
        run_id=review,
        process="code-review",
        subject={"manifest": {"mode": "feature"}},
        definitions={},
        handlers={},
        state=ProcessState(
            phase="checks",
            facts={"checks": {"verify": [receipt]}},
        ),
        revision=5,
    )
    before = command_facts(run.state)
    run.state.facts["final"] = [
        {"result": {"snapshot_id": snapshot, "pipeline_status": "INCOMPLETE"}}
    ]
    reference, _ = versioned_report(run)
    diagnostic = {
        "check_id": "verify",
        "candidate_attempt_id": attempt,
        "baseline_status": "UNAVAILABLE",
        "next_action": "diagnose_failure",
        "reason": "Feature Review has no local baseline",
        "settled": True,
        "report_ref": reference,
    }
    run.state.facts["check_failure_origins"] = {attempt: diagnostic}
    after = command_facts(run.state)
    request = "internal:review-check-origin:" + attempt
    command = command_identity("diagnose-check", {"attempt_id": attempt, "check": "verify"})
    assert transition_evidence(
        run, before, after, "diagnose-check", request, command, diagnostic
    ) == (
        None,
        None,
    )
    with pytest.raises(Invalid, match="diagnosis differs from its original transition"):
        transition_evidence(run, before, after, "note", request, command, diagnostic)
    with pytest.raises(Invalid, match="diagnosis differs from its original transition"):
        transition_evidence(
            run, before, after, "diagnose-check", request, command, {**diagnostic, "settled": False}
        )
    with pytest.raises(Invalid, match="missing its saved facts"):
        transition_evidence(run, before, before, "diagnose-check", request, command, diagnostic)


@pytest.mark.level("integration")
def test_local_baseline_cut_verifies_original_diagnosis_transition(tmp_path: Path) -> None:
    from factory.database.sqlite import review_db
    from factory.review import review_run
    from factory.review.command_execution import capture_command_evidence
    from factory.review.report_versions import ReviewRequest, origin_identity, versioned_report
    from factory.runtime.workflow_core import Invalid
    from tests.factory.review.test_check_failure_origin import FailureFixture

    fixture = FailureFixture(tmp_path, "normal")
    raw = {
        key: fixture.manifest[key]
        for key in (
            "mode",
            "target",
            "scope_files",
            "base_sha",
            "context",
            "command_selection_reason",
        )
    }
    with chdir(fixture.root):
        review = review_run.initialize_request(raw, "baseline-cut")["run_id"]
        result = review_run.check(review, "check", "candidate-check")
        assert result["status"] == "FAIL"
        diagnosed = review_run.diagnose_check(review_run.record(review), "check", None)
        assert diagnosed["baseline_status"] == "PASS"
        saved = review_run.record(review)

    reference, _ = versioned_report(saved)
    requested = ReviewRequest(
        parent="run-fixture-parent",
        workspace=str(fixture.root),
        origin=origin_identity(saved),
        snapshot=reference["snapshot_id"],
        managed=False,
        reports=(reference,),
        closure=None,
    )
    source = review_db.database_path(fixture.root)
    output = tmp_path / "baseline-cut.sqlite3"
    capture = partial(capture_command_evidence, fixture.root)
    review_db.project_cuts(source, output, {review: requested}, (), capture)
    with closing(sqlite3.connect(output)) as db:
        db.execute("BEGIN")
        cut, originals = review_db.read_cut_evidence(
            db, review, review_db.cut_ids(db)[review], requested
        )
        assert len(originals) == 2
        historical, report = review_db.read_publication(db, cut, reference)
        assert historical.revision == saved.revision
        assert report["check_failure_origin"]["baseline_status"] == "PASS"

    with review_db.database(fixture.root, write=True) as db:
        db.execute(
            "UPDATE process_transitions SET event='note' WHERE run_id=? AND event='diagnose-check'",
            (review,),
        )
    rejected = tmp_path / "renamed-diagnosis.sqlite3"
    with pytest.raises(Invalid, match="diagnosis differs from its original transition"):
        review_db.project_cuts(source, rejected, {review: requested}, (), capture)
    assert not rejected.exists()
