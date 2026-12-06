"""Exercise standalone archive verification with actual sealed report artifacts."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from factory.isolated_runs.contracts import Result
from factory.isolated_runs.history import Manifest, _check_evidence, inspect_archive
from factory.runtime.workflow_core import atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class ArchiveEvidenceTests(unittest.TestCase):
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

        directory = fixture.root / "archive"
        directory.mkdir()
        journal = directory / "journal.sqlite3"
        source = fixture.root / ".factory/memory/workflow.sqlite3"
        with (
            closing(sqlite3.connect(source)) as original,
            closing(sqlite3.connect(journal)) as copy,
        ):
            original.backup(copy)
        result = Result(outcome="cancelled", reason="fixture ended")
        checks = _check_evidence(journal, run_id, result)
        manifest = Manifest(
            run_id=run_id,
            result=result,
            git=None,
            metrics={},
            format_version=3,
            journal_sha256=digest(journal.read_bytes()),
            checks=checks,
        )
        expected = {failed["dispatch_id"]: "FAIL", passed["dispatch_id"]: "PASS"}
        for archived in (manifest, self.legacy(manifest, journal)):
            atomic_json(directory / "manifest.json", archived.model_dump(mode="json"))
            verified = inspect_archive(directory, run_id)
            self.assertEqual(verified["integrity"], "valid")
            receipts = verified["checks"]
            assert isinstance(receipts, list)
            self.assertEqual({item["dispatch_id"]: item["outcome"] for item in receipts}, expected)
        source_ids = {c.dispatch_id: c.source_sha256 for c in checks}
        self.assertEqual(source_ids[failed["dispatch_id"]], failed["source_hash"])
        self.assertEqual(source_ids[passed["dispatch_id"]], passed["source_hash"])
        self.assertTrue(all(c.criterion_sha256 != c.source_sha256 for c in checks))

        with closing(sqlite3.connect(journal)) as db, db:
            db.execute(
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (b"corrupt original", checks[0].evidence_sha256),
            )
        changed = manifest.model_copy(update={"journal_sha256": digest(journal.read_bytes())})
        atomic_json(directory / "manifest.json", changed.model_dump(mode="json"))
        self.assertEqual(inspect_archive(directory, run_id)["integrity"], "invalid")

    @staticmethod
    def legacy(manifest: Manifest, journal: Path) -> Manifest:
        checks = _check_evidence(journal, manifest.run_id, manifest.result, legacy_reports=True)
        return manifest.model_copy(update={"format_version": 2, "checks": checks})
