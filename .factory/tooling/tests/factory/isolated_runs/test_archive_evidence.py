"""Verify retained result evidence and reject obsolete archive inputs."""

import os
import sqlite3
import sys
import unittest
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from subprocess import Popen
from typing import cast
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_state,
    review_db,
    sqlite_lesson_trace_repository,
    sqlite_packet_repository,
    sqlite_process_repository,
    workflow_db,
)
from factory.database.sqlite.isolated_run_history import project_journal
from factory.isolated_runs.archive_files import (
    AbsentGit,
    BeforeStartEvidence,
    BeforeStartProof,
    CheckEvidence,
    JournalEvidence,
    LostEvidence,
    LostProof,
    ReceiptGit,
    ReceiptInput,
    ReceiptOwner,
    ReceiptReview,
    ReceiptWaits,
    ResultReceipt,
)
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import Result, WaitSpan
from factory.isolated_runs.history import (
    _verify_receipt_reviews,
    read_closed_journal,
    read_result_receipt,
    write_result_receipt,
)
from factory.isolated_runs.result_export import verify_export
from factory.isolated_runs.scheduler import wait_totals
from factory.processes.records import ProcessRun, ProcessState
from factory.project.profile_io import fingerprint
from factory.review.command_execution import capture_command_evidence
from factory.review.report_versions import evidence_requests, origin_identity, versioned_report
from factory.runtime import command_worker, verification
from factory.runtime.contracts import EngineVerification, ExecutionReceipt, StageFacts, State
from factory.runtime.history import report_history
from factory.runtime.packets.delivery import PacketDelivery
from factory.runtime.workflow_core import Invalid, atomic_json, digest, snapshot
from tests.factory.runtime import test_retro_transitions as retro_cases
from tests.factory.runtime.commands.test_programmatic_verification import CHECK, NODE, ready
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class ArchiveEvidenceTests(unittest.TestCase):
    def test_distinct_invalid_source_cannot_initialize_destination(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        target = fixture.root / "empty-target"
        target.mkdir()
        destination = workflow_db.database_path(target)
        old = fixture.root / "old.sqlite3"
        with closing(sqlite3.connect(old)) as db:
            db.execute("CREATE TABLE old_layout(id INTEGER PRIMARY KEY)")
        run_id = fixture.init()["run_id"]
        with self.assertRaisesRegex(Invalid, "Unsupported isolated Implement journal"):
            project_journal(target, old, run_id, None)
        self.assertFalse(destination.exists())

        fixture.ledger.archive("cancelled", "Fixture sealed")
        source = workflow_db.database_path(fixture.root)
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE runs SET summary='Changed after sealing' WHERE run_id=?", (run_id,))
        with self.assertRaisesRegex(Invalid, "Closed journal digest mismatch"):
            project_journal(target, source, run_id, None)
        self.assertFalse(destination.exists())

    def test_verify_retains_dispatch_outcomes_and_rejects_a_corrupt_original(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        run_id = fixture.init()["run_id"]
        node = "write-label"
        fixture.start(node)
        failed = fixture.report(node, "FAIL")
        fixture.ledger.finish(node, failed)
        fixture.ledger.retry(node, "tests", "correct the fixture", "worker stopped")
        fixture.start(node)
        passed = fixture.report(node)
        fixture.ledger.finish(node, passed)
        fixture.ledger.archive("cancelled", "fixture ended")

        journal = workflow_db.database_path(fixture.root)
        result = Result(outcome="cancelled", reason="fixture ended")
        with closing(sqlite3.connect(journal)) as db:
            db.execute("BEGIN")
            _, _, checks = read_closed_journal(db, run_id, result)
        expected = {failed["dispatch_id"]: "FAIL", passed["dispatch_id"]: "PASS"}
        self.assertEqual({item.dispatch_id: item.outcome for item in checks}, expected)
        source_ids = {c.dispatch_id: c.source_sha256 for c in checks}
        self.assertEqual(source_ids[failed["dispatch_id"]], failed["source_hash"])
        self.assertEqual(source_ids[passed["dispatch_id"]], passed["source_hash"])
        self.assertTrue(all(c.criterion_sha256 != c.source_sha256 for c in checks))

        directory = fixture.root / "obsolete-archive"
        directory.mkdir()
        manifest = directory / "manifest.json"
        for version in (1, 2, 3):
            with self.subTest(discarded_format=version):
                atomic_json(manifest, {"run_id": run_id, "format_version": version})
                before = manifest.read_bytes(), manifest.stat().st_ino
                with self.assertRaisesRegex(Invalid, "Unsupported portable result format"):
                    verify_export(directory, run_id)
                self.assertEqual(before, (manifest.read_bytes(), manifest.stat().st_ino))
                self.assertEqual(list(directory.iterdir()), [manifest])

        with closing(sqlite3.connect(journal)) as db, db:
            db.execute(
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (b"corrupt original", checks[0].evidence_sha256),
            )
        with closing(sqlite3.connect(journal)) as db:
            db.execute("BEGIN")
            with self.assertRaisesRegex(Invalid, "Artifact digest mismatch"):
                read_closed_journal(db, run_id, result)

    def test_linked_review_archive_requires_exact_record_and_report(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.init()
        review_id, second, unrelated_id = ("code-review-" + token * 28 for token in "abc")
        snapshot = "c" * 64
        policy = {"grouping": {"max_files": 4}}
        installed_graph = fixture.root / ".factory" / "graphs" / "code-review.yaml"
        installed_graph.parent.mkdir(parents=True, exist_ok=True)
        installed_graph.write_text("version: originally pinned")
        for child_id in (review_id, second, unrelated_id):
            sqlite_process_repository.create(
                fixture.root,
                ProcessRun(
                    run_id=child_id,
                    process="code-review",
                    subject={
                        "manifest": {"snapshot_id": snapshot},
                        "rules_policy": {**policy, "id": fingerprint(policy)},
                        "workspace": str(fixture.root.resolve()),
                    },
                    definitions={"code-review": installed_graph.read_text()},
                    handlers={"review/graph.py": "original"},
                    state=ProcessState(phase="intake"),
                    revision=0,
                ),
            )

        def advance(child_id: str, label: str, *, publish_report: bool = True) -> ProcessRun:
            previous = sqlite_process_repository.get(fixture.root, child_id)
            if publish_report:
                previous.state.facts.setdefault("final", []).append(
                    {
                        "result": {
                            "snapshot_id": snapshot,
                            "rules_policy_id": fingerprint(policy),
                            "label": label,
                        }
                    }
                )
            sqlite_process_repository.save(
                fixture.root,
                previous,
                label,
                label,
                "readiness" if not publish_report else "publish",
                {"label": label},
            )
            return sqlite_process_repository.get(fixture.root, child_id)

        first = advance(review_id, "first")
        ref1, _ = versioned_report(first)
        for revision in range(2, 17):
            advance(review_id, f"same-first-{revision}", publish_report=False)
        next_version = advance(review_id, "second")
        ref2, _ = versioned_report(next_version)
        other = advance(second, "other")
        ref_other, _ = versioned_report(other)
        advance(unrelated_id, "unrelated")
        for revision in range(18, 24):
            advance(review_id, f"same-second-{revision}", publish_report=False)
        advance(review_id, "unaccepted")
        installed_graph.write_text("version: replaced on disk")
        with fixture.ledger.locked():
            state = fixture.ledger.read()
            state["final_review"] = {"launch": "manual", "mode": "auto", "base_sha": None}
            state["review_bindings"] = {
                node: {
                    "key": node,
                    "snapshot_id": snapshot,
                    "obligations": "d" * 64,
                    "review_id": child.run_id,
                    "report": ref,
                }
                for node, child, ref in (
                    ("review-one", next_version, ref2),
                    ("review-two", other, ref_other),
                )
            }
            for node, child, ref in (
                ("review-one", first, ref1),
                ("review-one", next_version, ref2),
                ("review-two", other, ref_other),
            ):
                fixture.ledger.save(
                    state,
                    "review_linked",
                    node=node,
                    handoff=child.run_id,
                    request_id=node,
                    review_snapshot_id=snapshot,
                    review_origin_id=origin_identity(child),
                    review_report=ref,
                    sha256=ref["sha256"],
                )
        fixture.ledger.archive("cancelled", "fixture ended")
        state = fixture.ledger.read()
        requests, not_started = evidence_requests(state)

        directory = fixture.root / "retained-review"
        directory.mkdir()
        review = review_db.database_path(directory)
        review.parent.mkdir(parents=True)
        with self.assertRaisesRegex(Invalid, "Receipt is missing exact linked Review cuts"):
            _verify_receipt_reviews(directory, state, ())

        review_source = fixture.root / review_db.DATABASE
        failed = directory / "interrupted.sqlite3"
        with patch.object(graph_documents, "write", side_effect=Invalid("interrupted copy")):
            with self.assertRaisesRegex(Invalid, "interrupted copy"):
                review_db.project_cuts(
                    review_source, failed, requests, not_started, lambda _, __: {}
                )
        self.assertFalse(failed.exists())
        review_db.project_cuts(
            review_source,
            review,
            requests,
            not_started,
            partial(capture_command_evidence, fixture.root),
        )

        with review_db.database(fixture.root, write=True) as original:
            original.execute("BEGIN IMMEDIATE")
            ids = review_db.capture_cuts(
                original, original, requests, not_started, lambda _, __: {}
            )
            self.assertEqual(
                ids,
                review_db.capture_cuts(original, original, requests, not_started, lambda _, __: {}),
            )
            self.assertEqual(original.execute("SELECT count(*) FROM process_runs").fetchone(), (3,))
            with closing(sqlite3.connect(review)) as projected:
                projected.execute("BEGIN")
                self.assertEqual(ids, review_db.cut_ids(projected))
                self.assertEqual(
                    projected.execute("SELECT count(*) FROM process_runs").fetchone(), (0,)
                )
                self.assertEqual(
                    projected.execute("SELECT count(*) FROM process_transitions").fetchone(), (0,)
                )
                cut = review_db.read_cut(projected, review_id, ids[review_id], requests[review_id])
                self.assertEqual([item.revision for item in cut.publications], [1, 17])
                self.assertEqual([row.revision for row in cut.transitions], list(range(1, 18)))
                historical, report = review_db.read_publication(projected, cut, ref1)
                self.assertEqual(historical.revision, 1)
                self.assertEqual(
                    historical.definitions, {"code-review": "version: originally pinned"}
                )
                self.assertEqual(historical.handlers, {"review/graph.py": "original"})
                self.assertEqual(report["label"], "first")
                with self.assertRaisesRegex(
                    Invalid, "parent, candidate, definitions or accepted policy differs"
                ):
                    review_db.read_cut(
                        projected,
                        review_id,
                        ids[review_id],
                        replace(requests[review_id], origin="f" * 64),
                    )

        claims = tuple(
            ReceiptReview(review_id=child, cut_id=ids[child], reports=request.reports)
            for child, request in sorted(requests.items())
        )
        # The verifier opens only the retained cuts after the worker Review store leaves.
        review_source.unlink()
        _verify_receipt_reviews(directory, state, claims)
        with self.assertRaisesRegex(Invalid, "Receipt is missing exact linked Review cuts"):
            _verify_receipt_reviews(
                directory,
                state,
                (*claims, claims[0].model_copy(update={"review_id": unrelated_id})),
            )

        with closing(sqlite3.connect(review)) as projected, projected:
            projected.execute("BEGIN")
            child_cut = review_db.read_cut(
                projected, review_id, ids[review_id], requests[review_id]
            )
            projected.execute(
                "DELETE FROM graph_documents WHERE id=?", (child_cut.transitions[1].state_id,)
            )
        with self.assertRaisesRegex(Invalid, "Unknown graph input for this operation"):
            _verify_receipt_reviews(directory, state, claims)

    def test_archive_checks_walk_once_and_reopen_rejects_tampering_of_each_kind(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        verify = next(n for n in fixture.g["nodes"] if n["id"] == "verify-label")
        accept = next(n for n in fixture.g["nodes"] if n["id"] == "accept-label")
        for name in ("additional-one", "additional-two"):
            fixture.g["nodes"].append({**deepcopy(verify), "id": name})
            accept["depends_on"].append(name)
        run_id = fixture.init()["run_id"]
        node = "write-label"
        expected = {}
        for attempt in range(5):
            fixture.start(node)
            report = fixture.report(node, "PASS" if attempt == 4 else "FAIL")
            expected[report["dispatch_id"]] = report["outcome"]
            fixture.ledger.finish(node, report)
            if attempt < 4:
                fixture.ledger.retry(node, "tests", f"Correct fixture {attempt}", "worker stopped")
        for name in ("verify-label", "additional-one", "additional-two"):
            self.assertEqual("PASS", fixture.verify(name)["outcome"])
        fixture.ledger.archive("cancelled", "three checks and five reports")
        result = Result(outcome="cancelled", reason="three checks and five reports")
        source = workflow_db.database_path(fixture.root)
        with (
            patch.object(graph_state, "seal", wraps=graph_state.seal) as traversals,
            closing(sqlite3.connect(source)) as db,
        ):
            db.execute("BEGIN")
            _, _, checks = read_closed_journal(db, run_id, result)
        self.assertEqual(1, traversals.call_count)
        agent = {entry.dispatch_id: entry.outcome for entry in checks if entry.origin == "agent"}
        self.assertEqual(expected, agent)
        independent = [entry for entry in checks if entry.origin == "independent"]
        self.assertEqual(3, len(independent))
        self.assertTrue(
            all(entry.check_id == "behavior" and entry.outcome == "PASS" for entry in independent)
        )
        failed = next(
            entry for entry in checks if entry.origin == "agent" and entry.outcome == "FAIL"
        )
        passed = next(
            entry for entry in checks if entry.origin == "agent" and entry.outcome == "PASS"
        )
        mutations = (
            (
                "early-fail",
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (b"other fail", failed.evidence_sha256),
                "Artifact digest mismatch",
            ),
            (
                "later-pass",
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (b"other pass", passed.evidence_sha256),
                "Artifact digest mismatch",
            ),
            (
                "kind",
                "UPDATE artifacts SET kind='attachment' WHERE path=?",
                (failed.evidence,),
                "inventory mismatch",
            ),
            (
                "dispatch",
                "UPDATE artifacts SET dispatch_id='other' WHERE path=?",
                (failed.evidence,),
                "inventory mismatch",
            ),
            (
                "document-link",
                "UPDATE artifacts SET document_id=NULL WHERE path=?",
                (passed.evidence,),
                "inventory mismatch",
            ),
            (
                "document-value",
                """UPDATE graph_documents SET payload='{}'
                WHERE id=(SELECT document_id FROM artifacts WHERE path=?)""",
                (passed.evidence,),
                "Graph input digest mismatch",
            ),
        )
        for name, statement, params, error in mutations:
            with self.subTest(name=name), closing(sqlite3.connect(":memory:")) as db:
                with closing(sqlite3.connect(source)) as original:
                    original.backup(db)
                db.execute("BEGIN")
                self.assertEqual(1, db.execute(statement, params).rowcount)
                with self.assertRaisesRegex(Invalid, error):
                    read_closed_journal(db, run_id, result)

    def test_packet_and_lessons_remap_and_reject_tampering_before_acceptance(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        node = "write-label"
        binding = Binding(
            run_id="run-0123456789ab",
            workspace=str(fixture.root),
            config_path=fixture.config["_path"],
            task="Exercise the managed journal without a live environment",
            mode="shared",
        )
        control = fixture.root / "fixture-control"
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        with patch.dict(os.environ, {CONTROL: str(control)}):
            state = fixture.init()
            self.assertEqual((binding.run_id, "managed"), (state["run_id"], state["origin"]))
        fixture.start(node)
        fixture.ledger.prepare_packet(node)
        packet = fixture.ledger.read()["nodes"][node]["packet_file"]
        chunk = fixture.ledger.read_packet(node, packet, 1)
        while chunk["next"] is not None:
            chunk = fixture.ledger.read_packet(
                node, packet, chunk["next"], chunk["acknowledgement"]
            )
        fixture.ledger.confirm_packet(node, packet, chunk["acknowledgement"], chunk["materials"])
        catalog = "c" * 64
        for query in ("old fixture route", "new fixture route"):
            sqlite_lesson_trace_repository.record_search(
                fixture.root,
                binding.run_id,
                packet["dispatch_id"],
                query,
                1,
                [{"id": "fixture-lesson", "scope": "factory", "revision": "a" * 64}],
                None,
                catalog,
            )
        lesson = {"id": "fixture-lesson", "revision": "a" * 64, "result": "Used verified lesson"}
        fixture.ledger.finish(node, fixture.report(node, applied_lessons=[lesson]))
        fixture.ledger.archive("cancelled", "fixture ended")
        source = workflow_db.database_path(fixture.root)
        result = Result(outcome="cancelled", reason="fixture ended")
        with self.assertRaisesRegex(Invalid, "Invalid packet delivery receipt"):
            sqlite_packet_repository.save_receipt(
                fixture.root, packet, "late", PacketDelivery(1, 1)
            )
        with closing(sqlite3.connect(source)) as db:
            db.execute("BEGIN")
            original, proof, checks = read_closed_journal(db, binding.run_id, result)
            self.assertEqual(1, len(original.evidence.packets))
            self.assertEqual(2, len(original.evidence.searches))
            self.assertEqual(1, len(original.evidence.applications))
            source_packet = db.execute(
                "SELECT artifact_id FROM artifacts WHERE path=?", (packet["path"],)
            ).fetchone()[0]
            source_search = db.execute("SELECT min(id) FROM lesson_searches").fetchone()[0]

        host = fixture.root / "fixture-host"
        host.mkdir()
        with workflow_db.database(host, control=True) as db:
            db.execute(
                "INSERT INTO runs(run_id,status,revision,workspace,current,origin) VALUES ('other','active',1,'.',0,'direct')"
            )
            artifacts.put(db, "other", artifacts.Artifact("other", "attachment", b"other"))
            db.execute(
                "INSERT INTO lesson_searches(id,elapsed_ms,status,query_sha256) VALUES (100,0,'miss','other')"
            )
        for _ in range(2):
            project_journal(host, source, binding.run_id, None)
        with workflow_db.database(host, control=True) as db:
            db.execute("BEGIN")
            remapped, accepted, accepted_checks = read_closed_journal(db, binding.run_id, result)
            self.assertEqual(
                (proof, checks, original.evidence), (accepted, accepted_checks, remapped.evidence)
            )
            self.assertEqual("managed", remapped.state["origin"])
            self.assertNotEqual(
                source_packet,
                db.execute(
                    "SELECT artifact_id FROM artifacts WHERE path=?", (packet["path"],)
                ).fetchone()[0],
            )
            self.assertNotEqual(
                source_search,
                db.execute(
                    "SELECT min(id) FROM lesson_searches WHERE run_id=?", (binding.run_id,)
                ).fetchone()[0],
            )

        mutations = (
            ("remove-delivery", "DELETE FROM packet_deliveries", "Closed journal digest mismatch"),
            (
                "change-counter",
                "UPDATE packet_deliveries SET acknowledged=served-1",
                "Closed journal digest mismatch",
            ),
            (
                "change-recipient",
                "UPDATE packet_deliveries SET recipient='foreign'",
                "Closed journal digest mismatch",
            ),
            (
                "extra-delivery",
                """INSERT INTO packet_deliveries SELECT artifact_id,'foreign',
                source_hash,revision,served,acknowledged FROM packet_deliveries""",
                "Closed journal digest mismatch",
            ),
            (
                "alter-hit",
                "UPDATE lesson_hits SET lesson_id='foreign'",
                "Closed journal digest mismatch",
            ),
            (
                "drop-evidence",
                "DELETE FROM lesson_search_evidence",
                "Closed journal digest mismatch",
            ),
            ("drop-application", "DELETE FROM report_lessons", "Closed journal digest mismatch"),
            (
                "drop-original",
                "DELETE FROM artifacts WHERE kind='packet'",
                "Closed journal digest mismatch",
            ),
            (
                "drop-sealed",
                "DELETE FROM sealed_artifacts WHERE kind='packet'",
                "Closed journal digest mismatch",
            ),
        )
        for index, (name, statement, error) in enumerate(mutations):
            copy = fixture.root / f"tampered-{index}.sqlite3"
            with self.subTest(name=name):
                with (
                    closing(sqlite3.connect(source)) as db,
                    closing(sqlite3.connect(copy)) as target,
                ):
                    db.backup(target)
                    target.execute(statement)
                    target.commit()
                with self.assertRaisesRegex(Invalid, error):
                    project_journal(host, copy, binding.run_id, None)

    def test_lost_receipt_has_positions_and_never_claims_a_verified_journal(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        receipt = ResultReceipt(
            owner=ReceiptOwner(
                controller_id="controller", project_id="fixture", run_id="run-0123456789ab"
            ),
            input=ReceiptInput(
                request_key_digest="a" * 64,
                definition_sha256="b" * 64,
                accepted_input_identity="c" * 64,
            ),
            result=Result(outcome="failed", reason="confirmed loss"),
            evidence=LostEvidence(
                last_confirmed_status=None,
                proof=LostProof(
                    reason="provider reports a removed resource",
                    fact_position=2,
                    artifact_position=1,
                    private_inventory_digest="d" * 64,
                ),
            ),
            git=AbsentGit(reason="result objects unavailable"),
            waits=ReceiptWaits(run_intervals=(), worker_intervals_by_dispatch={}),
        )
        with workflow_db.database(fixture.root) as db:
            key = write_result_receipt(db, receipt)
            self.assertEqual(receipt.result_id, key)
            self.assertEqual(key, write_result_receipt(db, receipt))
            self.assertEqual(receipt, read_result_receipt(db, key))
            self.assertEqual([], db.execute("SELECT run_id FROM closed_runs").fetchall())
        with self.assertRaisesRegex(ValidationError, "Completed receipt lacks"):
            ResultReceipt.model_validate(
                {
                    **receipt.model_dump(),
                    "result": Result(
                        outcome="completed", reason="forged completed", accepted_sha="e" * 40
                    ),
                }
            )

    def test_receipt_round_trips_before_start_accepted_git_and_recovery_git(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        owner = ReceiptOwner(
            controller_id="controller", project_id="fixture", run_id="run-0123456789ab"
        )
        incoming = ReceiptInput(
            request_key_digest="a" * 64,
            definition_sha256="b" * 64,
            accepted_input_identity="c" * 64,
        )
        waits = ReceiptWaits(
            run_intervals=(WaitSpan(reason="host_slot", began_at=1.0, ended_at=1.0),),
            worker_intervals_by_dispatch={
                "worker": (WaitSpan(reason="provider", began_at=2.0),),
            },
        )
        self.assertEqual(
            wait_totals(waits.run_intervals),
            {"host_slot": {"measured_seconds": 0.0, "incomplete": 0}},
        )
        self.assertEqual(
            wait_totals(waits.worker_intervals_by_dispatch["worker"]),
            {"provider": {"measured_seconds": None, "incomplete": 1}},
        )
        journal = JournalEvidence(
            seal="a" * 64,
            inventory_digest="b" * 64,
            packet_digest="c" * 64,
            lessons_digest="d" * 64,
            teacher_seed_id="e" * 64,
        )
        receipts = (
            ResultReceipt(
                owner=owner,
                input=incoming,
                waits=waits,
                result=Result(outcome="cancelled", reason="Stopped before admission"),
                evidence=BeforeStartEvidence(proof=BeforeStartProof(authority_id="d" * 64)),
                git=AbsentGit(reason="No result Git exists before admission"),
            ),
            ResultReceipt(
                owner=owner,
                input=incoming,
                waits=waits,
                result=Result(outcome="completed", reason="Accepted", accepted_sha="b" * 40),
                evidence=journal,
                git=ReceiptGit(kind="accepted", base="a" * 40, head="b" * 40, tree="c" * 40),
            ),
            ResultReceipt(
                owner=owner,
                input=incoming,
                waits=waits,
                result=Result(outcome="failed", reason="Retained known recovery image"),
                evidence=journal.model_copy(update={"teacher_seed_id": None}),
                git=ReceiptGit(kind="recovery", base="a" * 40, head="b" * 40, tree="c" * 40),
            ),
        )
        with workflow_db.database(fixture.root) as db:
            keys = [write_result_receipt(db, item) for item in receipts]
            self.assertEqual(3, len(set(keys)))
            self.assertEqual(receipts, tuple(read_result_receipt(db, key) for key in keys))
            self.assertEqual([], db.execute("SELECT run_id FROM closed_runs").fetchall())

    def test_receipt_check_shape_rejects_forged_digests_and_outcomes(self) -> None:
        command = CheckEvidence(
            check_id="fixture-command",
            dispatch_id="runner",
            criterion_sha256="a" * 64,
            source_sha256="b" * 64,
            command_sha256="c" * 64,
            outcome="BLOCKED",
            evidence=".factory/memory/history/run-0123456789ab/checks/pending.log",
            evidence_sha256=None,
            origin="unknown",
            execution_id="d" * 64,
            receipt_sha256="e" * 64,
        )
        report = CheckEvidence(
            check_id="fixture-author",
            dispatch_id="author",
            criterion_sha256="f" * 64,
            source_sha256="b" * 64,
            command_sha256=None,
            outcome="PASS",
            evidence=".factory/memory/history/run-0123456789ab/reports/final.md",
            evidence_sha256="a" * 64,
            origin="agent",
            receipt_sha256="b" * 64,
        )
        receipt = ResultReceipt(
            owner=ReceiptOwner(
                controller_id="controller", project_id="fixture", run_id="run-0123456789ab"
            ),
            input=ReceiptInput(
                request_key_digest="a" * 64,
                definition_sha256="b" * 64,
                accepted_input_identity="c" * 64,
            ),
            result=Result(
                outcome="cancelled", reason="Known terminal state, incomplete command proof"
            ),
            evidence=JournalEvidence(
                seal="d" * 64,
                inventory_digest="e" * 64,
                packet_digest="f" * 64,
                lessons_digest="a" * 64,
            ),
            git=AbsentGit(reason="cancelled before Git capture"),
            waits=ReceiptWaits(run_intervals=(), worker_intervals_by_dispatch={}),
            checks=(command, report),
        )
        fixture = WorkflowFixture(self.addCleanup)
        with workflow_db.database(fixture.root) as db:
            result_id = write_result_receipt(db, receipt)
            self.assertEqual(receipt, read_result_receipt(db, result_id))
            for index, field, value, error in (
                (0, "criterion_sha256", "broken", "criterion_sha256"),
                (0, "source_sha256", "broken", "source_sha256"),
                (0, "command_sha256", "broken", "command_sha256"),
                (0, "outcome", "INVENTED", "outcome"),
                (1, "outcome", "RUNNING", "Invalid agent check provenance"),
                (0, "outcome", "RUNNING", "Missing or unfinished receipt check provenance"),
                (0, "outcome", "PASS", "Invalid command check provenance"),
                (0, "outcome", "FAIL", "Invalid command check provenance"),
            ):
                with self.subTest(index=index, field=field):
                    raw = receipt.model_dump(mode="json")
                    raw["checks"][index][field] = value
                    tampered = graph_documents.write(db, "result-receipt", raw)
                    with self.assertRaisesRegex(ValidationError, error):
                        read_result_receipt(db, tampered)

    def test_closed_commands_reopen_across_prior_source_reintake(self) -> None:
        f = WorkflowFixture(self.addCleanup)
        source = f.root / "task.md"
        source.write_text("Original authorized request")
        f.g["sources"]["request"].pop("text")
        f.g["sources"]["request"]["path"] = "task.md"
        next(node for node in f.g["nodes"] if node["id"] == "write-label")["read"] = ["task.md"]
        run = f.init()["run_id"]
        f.complete()
        before = f.ledger.read()
        old = before["nodes"]["verify-label"]["engine_verification"]["receipts"]["behavior"]
        source.write_text("New requirements authorized by the owner")
        f.ledger.reintake(
            deepcopy(before["graph"]), "Owner changed the request", "synthetic approval"
        )
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        updated = f.verify()
        self.assertEqual("PASS", updated["outcome"])
        new = updated["receipts"]["behavior"]
        f.ledger.archive("cancelled", "both source versions retained")
        state = f.ledger.read()
        event = next(e for e in state["events"] if e["event"] == "source_reintake")
        self.assertEqual(
            "Original authorized request", event["previous_config"]["_documents"][str(source)]
        )
        self.assertEqual(
            "New requirements authorized by the owner", state["config"]["_documents"][str(source)]
        )
        self.assertNotEqual(old, new)
        result = Result(outcome="cancelled", reason="both source versions retained")
        db = self._source_copy(f.root)
        _, _, checks = read_closed_journal(db, run, result)
        actual = {c.execution_id: c.source_sha256 for c in checks if c.origin == "independent"}
        self.assertEqual(
            {
                old: event["previous_graph"]["sources"]["request"]["hash"],
                new: state["graph"]["sources"]["request"]["hash"],
            },
            actual,
        )
        event["previous_config"]["_files"][str(source)] = "a" * 64
        self._reseal(db, state)
        with self.assertRaisesRegex(Invalid, "Archived engine grant differs"):
            read_closed_journal(db, run, result)

    def test_report_lookup_rejects_a_noncanonical_path_before_database_access(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        run = fixture.init()["run_id"]
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        ref = fixture.ledger.read()["nodes"]["write-label"]["report_ref"]
        forged = {**ref, "path": f".factory/memory/history/{run}/reports/../foreign.md"}
        with self.assertRaisesRegex(Invalid, "Expected a canonical memory evidence path"):
            report_history.read(fixture.root, forged)

    def _source_copy(self, root: Path) -> sqlite3.Connection:
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with closing(sqlite3.connect(workflow_db.database_path(root))) as source:
            source.backup(db)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN")
        return db

    def _reseal(self, db: sqlite3.Connection, state: State) -> None:
        graph_state.write(db, state)
        run = state["run_id"]
        db.execute("UPDATE runs SET sha256=? WHERE run_id=?", (graph_state.seal(db, run), run))

    def test_worker_command_and_report_are_bound_to_the_historical_assignment(self) -> None:
        case = retro_cases.RetroTransitionsTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.generator_setup(False)
        f = case.f
        first = f.ledger.run_check("write-label", "generate", "old-command")
        command = f.ledger.run_check("write-label", "generate", "current-command")
        self.assertEqual(("PASS", "PASS"), (first["result"], command["result"]))
        f.ledger.finish(
            "write-label", f.report("write-label", checks=[command], stage_result="VERIFIED")
        )
        f.ledger.archive("cancelled", "worker evidence retained")
        state = f.ledger.read()
        run = state["run_id"]
        result = Result(outcome="cancelled", reason="worker evidence retained")
        db = self._source_copy(f.root)
        _, _, checks = read_closed_journal(db, run, result)
        receipts = [entry for entry in checks if entry.origin == "independent"]
        self.assertEqual(
            {first["execution_id"]: "PASS", command["execution_id"]: "PASS"},
            {c.execution_id: c.outcome for c in receipts},
        )
        for field, value, error in (
            ("source_hash", "a" * 64, "Archived check source or assignment differs"),
            ("dispatch_id", "foreign", "Archived check start, completion or dispatch differs"),
            ("command", ["expanded-launcher"], "Check result provenance differs"),
            ("exit_code", -9, "normal exit"),
            ("reason", "Unknown error", "block reason"),
            ("criteria", ["foreign"], "Archived command identity or assigned check differs"),
            ("engine_grant", "b" * 64, "Archived worker check has an engine grant"),
        ):
            with self.subTest(field=field):
                altered = deepcopy(state)
                record = altered["executions"][command["execution_id"]]
                if field == "command":
                    assert isinstance(value, list)
                    record["result"]["command"] = value
                elif field == "exit_code":
                    assert isinstance(value, int)
                    record["result"]["exit_code"] = value
                elif field == "reason":
                    assert isinstance(value, str)
                    record["result"]["reason"] = value
                elif field == "criteria":
                    assert isinstance(value, list)
                    record["spec"]["criteria"] = value
                    record["result"]["criteria"] = value
                else:
                    assert isinstance(value, str)
                    if field == "source_hash":
                        record["source_hash"] = value
                    elif field == "dispatch_id":
                        record["dispatch_id"] = value
                    else:
                        record["engine_grant"] = value
                db.execute("SAVEPOINT control")
                try:
                    self._reseal(db, altered)
                    with self.assertRaisesRegex(Invalid, error):
                        read_closed_journal(db, run, result)
                finally:
                    db.execute("ROLLBACK TO control")
                    db.execute("RELEASE control")

    def test_composite_requires_ordered_prefix_and_all_passing_stages_on_success(self) -> None:
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code):
                case = retro_cases.RetroTransitionsTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.composite_policy(
                    '{"mode":"full","selected":3,"completed":3}', exit_code, extra_stages=True
                )
                f = case.f
                verdict = f.verify()
                outcome = "PASS" if exit_code == 0 else "FAIL"
                self.assertEqual(outcome, verdict["outcome"])
                f.ledger.archive("cancelled", "composite evidence retained")
                state = f.ledger.read()
                run = state["run_id"]
                result = Result(outcome="cancelled", reason="composite evidence retained")
                db = self._source_copy(f.root)
                _, _, checks = read_closed_journal(db, run, result)
                outcomes = {c.check_id: c.outcome for c in checks if c.origin == "independent"}
                self.assertEqual(
                    ("PASS", outcome), (outcomes["preflight"], outcomes["actual-tests"])
                )
                self.assertEqual(exit_code == 0, "skipped" in outcomes)
                parent = next(
                    record
                    for record in state["executions"].values()
                    if record["spec"]["id"] == "aggregate"
                )
                if exit_code == 0:
                    broken = deepcopy(state)
                    missing = parent["composite_stages"][-1]["execution_id"]
                    del broken["executions"][missing]
                    db.execute("SAVEPOINT missing")
                    self._reseal(db, broken)
                    with self.assertRaisesRegex(Invalid, "Passing composite lacks a stage receipt"):
                        read_closed_journal(db, run, result)
                    db.execute("ROLLBACK TO missing")
                    db.execute("RELEASE missing")
                    broken = deepcopy(state)
                    stage = next(
                        item
                        for item in broken["executions"].values()
                        if item["spec"]["id"] == "actual-tests"
                    )
                    stage["selection"]["tests"] = ["one", "two", "three", "unexecuted"]
                    db.execute("SAVEPOINT excess")
                    self._reseal(db, broken)
                    with self.assertRaisesRegex(Invalid, "inconsistent completed and skipped IDs"):
                        read_closed_journal(db, run, result)
                    db.execute("ROLLBACK TO excess")
                    db.execute("RELEASE excess")
                parent["composite_stages"].reverse()
                node = next(n for n in state["graph"]["nodes"] if n["id"] == "verify-label")
                parent["engine_grant"] = verification.grant_for(state, node, parent)
                self._reseal(db, state)
                with self.assertRaisesRegex(
                    Invalid, "Archived composite stage order or test proof differs"
                ):
                    read_closed_journal(db, run, result)

    def _composite_drift(
        self, later: bool, restore_before_reconciliation: bool = True
    ) -> tuple[WorkflowFixture, State, str]:
        case = retro_cases.RetroTransitionsTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.composite_policy('{"mode":"full","selected":3,"completed":3}', extra_stages=True)
        f = case.f
        path = f.root / "lib/example.dart"
        original = path.read_bytes()
        reason = (
            "Command inputs drifted before stage"
            if later
            else "Command inputs drifted before launch"
        )
        launch = command_worker.launch
        facts = command_worker.facts
        composite: dict[str, dict[str, object]] = {}

        def capture_drift(
            root: Path, execution_id: str, record: ExecutionReceipt
        ) -> Popen[bytes] | None:
            if not (stages := record.get("composite_stages")):
                return launch(root, execution_id, record)
            child = stages[1] if later else stages[0]
            original_files = snapshot(root, record["input_scope"])
            path.write_bytes(b"drift while supervisor launches a stage")
            different = snapshot(root, record["input_scope"])
            if restore_before_reconciliation:
                path.write_bytes(original)
            results: dict[str, StageFacts] = {}
            for key, output, files, content in (
                (child["execution_id"], child["output"], different, reason + "\n"),
                (
                    execution_id,
                    record["output"],
                    original_files if later else different,
                    f"{child['spec']['id']}: exit=None error={reason} ({child['output']})\n",
                ),
            ):
                (root / output).write_text(content)
                results[key] = {
                    "input_scope": record["input_scope"],
                    "files": files,
                    "after_files": files,
                    "exit_code": None,
                    "error": reason,
                    "output_hash": digest(content.encode()),
                }
            if later:
                first = stages[0]
                content = "first stage ran before the input drift\n"
                (root / first["output"]).write_text(content)
                results[first["execution_id"]] = {
                    "input_scope": record["input_scope"],
                    "files": original_files,
                    "after_files": original_files,
                    "exit_code": 0,
                    "error": None,
                    "output_hash": digest(content.encode()),
                }
            composite[execution_id] = {"stages": results}
            return None

        def observed(execution_id: str, record: ExecutionReceipt) -> dict[str, object] | None:
            if execution_id in composite:
                return composite[execution_id]
            return facts(execution_id, record)

        try:
            with (
                patch.object(command_worker, "launch", side_effect=capture_drift),
                patch.object(command_worker, "facts", side_effect=observed),
            ):
                self.assertEqual("BLOCKED", f.verify()["outcome"])
        finally:
            if not restore_before_reconciliation:
                path.write_bytes(original)
        self.assertEqual(original, path.read_bytes())
        f.ledger.archive("cancelled", "composite drift retained")
        (key,) = composite
        return f, f.ledger.read(), key

    def test_composite_drift_restored_before_reconciliation_preserves_unknown_authority(
        self,
    ) -> None:
        f, state, key = self._composite_drift(later=False)
        run = state["run_id"]
        reason = "Command inputs drifted before launch"
        parent = state["executions"][key]
        child = state["executions"][parent["composite_stages"][0]["execution_id"]]
        self.assertEqual(
            ("BLOCKED", None, reason),
            (child["status"], child["result"]["exit_code"], child["error"]),
        )
        self.assertEqual("Composite stage preflight: " + reason, parent["error"])
        result = Result(outcome="cancelled", reason="composite drift retained")
        db = self._source_copy(f.root)
        _, _, checks = read_closed_journal(db, run, result)
        self.assertEqual(
            {"aggregate", "preflight"}, {c.check_id for c in checks if c.origin == "unknown"}
        )
        invented = "Composite stage preflight: " + reason + " (invented)"
        parent["error"] = invented
        self._reseal(db, state)
        with self.assertRaisesRegex(Invalid, "block reason"):
            read_closed_journal(db, run, result)
        parent["result"]["reason"] = invented
        self._reseal(db, state)
        with self.assertRaisesRegex(Invalid, "Archived engine grant differs"):
            read_closed_journal(db, run, result)

    def test_later_composite_drift_child_remains_unknown_even_with_valid_parent(self) -> None:
        for restored in (True, False):
            with self.subTest(restored=restored):
                f, state, key = self._composite_drift(
                    later=True, restore_before_reconciliation=restored
                )
                run = state["run_id"]
                parent = state["executions"][key]
                late = state["executions"][parent["composite_stages"][1]["execution_id"]]
                reason = (
                    "Command inputs drifted before stage"
                    if restored
                    else "Verification inputs changed since reservation"
                )
                self.assertEqual(reason, late["error"])
                self.assertIsNone(late["result"]["exit_code"])
                with closing(sqlite3.connect(workflow_db.database_path(f.root))) as db:
                    db.execute("BEGIN")
                    _, _, checks = read_closed_journal(
                        db, run, Result(outcome="cancelled", reason="composite drift retained")
                    )
                outcomes = {c.check_id: (c.outcome, c.origin) for c in checks}
                self.assertEqual(("BLOCKED", "independent"), outcomes["aggregate"])
                self.assertEqual(
                    ("PASS" if restored else "BLOCKED", "independent"), outcomes["preflight"]
                )
                self.assertEqual(("BLOCKED", "unknown"), outcomes["actual-tests"])

    def test_abandoned_and_launch_drift_checks_preserve_blocked_evidence(self) -> None:
        changed_file = "lib/example.dart"
        changed = b"changed after reservation and supervisor ownership"
        reason = "Command inputs drifted before launch"

        def observe_drift(root: Path, execution_id: str, record: ExecutionReceipt) -> None:
            (root / changed_file).write_bytes(changed)
            (root / record["output"]).write_text(reason + "\n")

        def drifted_facts(execution_id: str, record: ExecutionReceipt) -> dict[str, object]:
            files = {**record["files"], changed_file: digest(changed)}
            facts: StageFacts = {
                "input_scope": record["input_scope"],
                "files": files,
                "after_files": files,
                "exit_code": None,
                "error": reason,
                "output_hash": digest((reason + "\n").encode()),
            }
            return {"stages": {execution_id: facts}}

        for abandoned in (True, False):
            with self.subTest(abandoned=abandoned):
                case = retro_cases.RetroTransitionsTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.ready_check("raise AssertionError('must not run')")
                f = case.f
                node = "verify-label"
                ticket = f.ledger.read()["nodes"][node]["dispatch_id"]
                if abandoned:
                    with (
                        patch.object(
                            command_worker,
                            "launch",
                            side_effect=RuntimeError("fixture launch abandoned"),
                        ),
                        self.assertRaisesRegex(RuntimeError, "fixture launch abandoned"),
                    ):
                        case.run_behavior()
                    active = f.ledger.active_commands(f.ledger.read())
                    (key,) = active
                    self.assertEqual(
                        "BLOCKED", f.ledger.reconcile_check(key, abandon_unstarted=True)["result"]
                    )
                else:
                    with (
                        patch.object(command_worker, "launch", side_effect=observe_drift),
                        patch.object(command_worker, "facts", side_effect=drifted_facts),
                    ):
                        self.assertEqual("BLOCKED", case.run_behavior()["result"])
                self.assertEqual(
                    "BLOCKED", cast(EngineVerification, f.ledger.verify(node, ticket))["outcome"]
                )
                f.ledger.archive("cancelled", "blocked evidence retained")
                run = f.ledger.read()["run_id"]
                db = self._source_copy(f.root)
                _, _, checks = read_closed_journal(
                    db, run, Result(outcome="cancelled", reason="blocked evidence retained")
                )
                (blocked,) = [c for c in checks if c.check_id == "behavior"]
                self.assertEqual("BLOCKED", blocked.outcome)
                self.assertEqual("independent" if abandoned else "unknown", blocked.origin)
                if abandoned:
                    self.assertIsNone(blocked.evidence_sha256)


@pytest.mark.level("integration")
def test_protected_failed_check_uses_scope_and_grant_from_before_approval(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    path = "lib/allowed.dart"
    ledger = ready(
        root,
        request,
        tmp_path,
        reserve=False,
        execution={
            "argv": [
                sys.executable,
                "-c",
                f"from pathlib import Path; raise SystemExit(not Path({path!r}).exists())",
            ],
            "cwd": ".",
            "timeout_seconds": 10,
        },
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    red = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert red["outcome"] == "FAIL"
    candidate = b"approved\n"
    approval = ledger.request_approval(
        NODE,
        ticket,
        {
            "action": "update-example",
            "execution_id": red["receipts"][CHECK],
            "evidence": "Test fixture permits this exact file",
            "files": {path: digest(candidate)},
        },
    )
    (root / path).write_bytes(candidate)
    ledger.resume_approved(NODE, approval["id"], "Synthetic owner approves exact candidate")
    next_ticket = ledger.next_actions()["verification_tickets"][NODE]
    green = cast(EngineVerification, ledger.verify(NODE, next_ticket))
    assert green["outcome"] == "PASS"
    ledger.archive("cancelled", "protected evidence retained")
    state = ledger.read()
    with closing(sqlite3.connect(workflow_db.database_path(root))) as db:
        db.execute("BEGIN")
        _, _, checks = read_closed_journal(
            db, state["run_id"], Result(outcome="cancelled", reason="protected evidence retained")
        )
    receipts = {c.dispatch_id: c for c in checks if c.origin == "independent"}
    assert receipts[ticket].outcome == "FAIL" and receipts[next_ticket].outcome == "PASS"
    assert receipts[ticket].criterion_sha256 != receipts[next_ticket].criterion_sha256
