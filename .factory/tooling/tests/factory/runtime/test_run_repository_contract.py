"""Observable storage guarantees shared by workflow database implementations."""

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.database.port import DatabaseBackend
from factory.database.provider import use_database
from factory.database.sqlite import artifacts, layout, sqlite_run_repository
from factory.database.sqlite.adapter import SQLiteDatabaseBackend, artifact_file
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.workflow_db import database, database_path
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    ARTIFACT_PAGE_BYTES,
    ARTIFACT_PAGE_ITEMS,
    Artifact,
    ArtifactDeferred,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class RunRepositoryContractTests(unittest.TestCase):
    def open_backend(self, root: Path) -> DatabaseBackend:
        """Open this checkout’s isolated store, preserving any data from a previous call."""
        return SQLiteDatabaseBackend()

    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup)
        self.root = self.fixture.root
        self.db = self.open_backend(self.root)
        self.enterContext(use_database(self.db))
        self.fixture.ledger = Ledger(self.root)

    def test_observation_waits_for_the_first_committed_workflow_layout(self) -> None:
        path = database_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        run = "run-000000000001"
        self.assertIsNone(self.db.runs.observation_slice(self.root, run, 0, 64))
        self.assertFalse(path.exists())

        journal = path.with_name(path.name + "-journal")
        journal.touch()
        with self.assertRaisesRegex(Invalid, "Missing SQLite database for sidecar"):
            self.db.runs.observation_slice(self.root, run, 0, 64)
        journal.unlink()

        with closing(sqlite3.connect(path)) as writer:
            self.assertIsNone(self.db.runs.observation_slice(self.root, run, 0, 64))
            check_layout(writer, SCHEMA, "workflow database", initialize=True)
            self.assertTrue(writer.in_transaction)
            self.assertEqual(path.stat().st_size, 0)
            self.assertTrue(journal.is_file())
            self.assertIsNone(self.db.runs.observation_slice(self.root, run, 0, 64))
            with self.assertRaisesRegex(Invalid, "Missing SQLite database for sidecar"):
                self.db.runs.observation_slice(self.root, run, 1, 64)
            writer.commit()
            self.assertIsNone(self.db.runs.observation_slice(self.root, run, 0, 64))

        state = self.fixture.init()
        actual = self.db.runs.observation_slice(self.root, state["run_id"], 0, 64)
        self.assertIsNotNone(actual)
        assert actual is not None
        self.assertEqual(list(actual.events), state["events"])

    def test_quiet_wal_observation_uses_one_private_snapshot(self) -> None:
        state = self.fixture.init()
        path = database_path(self.root)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        before = set(path.parent.iterdir())
        original = path.read_bytes()
        identity = path.stat().st_ino
        self.assertTrue(
            all(
                path.with_name(path.name + suffix) not in before
                for suffix in layout.SQLITE_SIDECARS
            )
        )
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens:
            actual = self.db.runs.observation_slice(self.root, state["run_id"], 0, 64)
        assert actual is not None
        self.assertEqual(list(actual.events), state["events"])
        (uri,) = [call.args[0] for call in opens.call_args_list if call.args[0] != ":memory:"]
        self.assertTrue(uri.endswith("/store?mode=ro"))
        self.assertFalse(uri.startswith(path.as_uri()))
        self.assertEqual(set(path.parent.iterdir()), before)
        self.assertEqual(path.stat().st_ino, identity)
        self.assertEqual(path.read_bytes(), original)

        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(original)

        def replace_source(*_args: object) -> None:
            replacement.replace(path)

        with (
            patch.object(sqlite_run_repository, "_read_slice", side_effect=replace_source),
            self.assertRaisesRegex(Invalid, "Storage changed during preflight"),
        ):
            self.db.runs.observation_slice(self.root, state["run_id"], 0, 64)
        self.assertEqual(set(path.parent.iterdir()), before)

    def test_observation_rejects_an_unsupported_initial_layout(self) -> None:
        path = database_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE obsolete(revision TEXT)")
        with self.assertRaisesRegex(Invalid, "Unsupported workflow database"):
            self.db.runs.observation_slice(self.root, "run-000000000001", 0, 64)

    def test_observation_rechecks_main_if_the_initial_rollback_file_appears(self) -> None:
        path = database_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        original = layout._check_regular_file
        writers: list[sqlite3.Connection] = []

        def start_publication(candidate: Path) -> object:
            result = original(candidate)
            if candidate == path and result is None and not writers:
                writer = self.enterContext(closing(sqlite3.connect(path)))
                check_layout(writer, SCHEMA, "workflow database", initialize=True)
                writers.append(writer)
            return result

        with (
            patch.object(layout, "_check_regular_file", side_effect=start_publication),
            layout.observation_snapshot(path, SCHEMA, "workflow database", 5, initial=True) as db,
        ):
            self.assertIsNone(db)
        [writer] = writers
        assert writer.in_transaction
        writer.commit()

    def test_state_and_evidence_commit_and_roll_back_together(self) -> None:
        state = self.fixture.init()
        run = state["run_id"]
        self.assertEqual(self.db.runs.get_current(self.root), state)
        saved = deepcopy(state)
        saved["pause_reason"] = "review"
        first = Artifact("first.txt", "attachment", b"first")
        self.db.runs.save_progress(self.root, saved, (first,))
        self.assertEqual(self.db.runs.get_current(self.root), saved)
        self.assertEqual(
            self.db.history.stored_evidence(self.root, run, first.name, allow_loose=False), b"first"
        )

        proposed = deepcopy(saved)
        proposed["pause_reason"] = "different review"
        second = Artifact("second.txt", "attachment", b"second")
        invalid = Artifact("bad.txt", "attachment", b"changed", expected="0" * 64)
        with self.assertRaises(Invalid):
            self.db.runs.save_progress(self.root, proposed, (second, invalid))
        self.assertEqual(self.db.runs.get_current(self.root), saved)
        self.assertIsNone(
            self.db.history.stored_evidence(self.root, run, second.name, allow_loose=True)
        )

    def test_retried_archive_preserves_history_and_one_teacher_job(self) -> None:
        state = self.fixture.init()
        self.fixture.complete()
        location = self.fixture.ledger.archive("completed", "accepted")
        reopened_db = self.open_backend(self.root)
        self.enterContext(use_database(reopened_db))
        reopened = Ledger(self.root)
        self.assertEqual(reopened.archive("completed", "accepted"), location)
        archived = reopened_db.history.archived_state(self.root, state["run_id"])
        self.assertEqual(archived["status"], "completed")
        jobs = reopened_db.teacher.pending(
            self.root, False, lambda: archived["lesson_run_checkout"]
        )
        self.assertEqual(jobs, [archived["final_teacher_event"]])
        reopened.clean()
        self.assertFalse(reopened_db.runs.has_current(self.root))
        self.assertEqual(reopened_db.history.archived_state(self.root, state["run_id"]), archived)

    def test_artifact_snapshot_seeks_run_local_ordinals_across_concurrent_appends(self) -> None:
        run = self.fixture.init()["run_id"]
        other = "run-000000000022"
        prefix = f".factory/memory/history/{run}"
        neighbor = Artifact(f".factory/memory/history/{other}/second-id", "attachment", b"neighbor")
        first_bytes = b"F" * (ARTIFACT_CHUNK_BYTES + 1)
        first = Artifact(f"{prefix}/z-first", "attachment", first_bytes)
        second = Artifact(f"{prefix}/a-second", "attachment", b"second")
        late = Artifact(f"{prefix}/late", "attachment", b"late")
        runs = self.db.runs
        with database(self.root) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            db.execute(
                """INSERT INTO runs(run_id,status,revision,workspace,current,origin)
                   VALUES (?,'active',0,'fixture',0,'managed')""",
                (other,),
            )
        runs.store_artifact(self.root, run, first)
        runs.store_artifact(self.root, other, neighbor)
        runs.store_artifact(self.root, run, second)
        self.assertEqual(runs.artifact_head(self.root, run), 2)
        collect = artifacts.collect

        def check_read_only(
            db: sqlite3.Connection, run_id: str, window: ArtifactRange
        ) -> ArtifactPage | ArtifactDeferred:
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("UPDATE artifacts SET path=path WHERE run_id=?", (run_id,))
            return collect(db, run_id, window)

        with (
            patch.object(artifacts, "collect", side_effect=check_read_only),
            ThreadPoolExecutor(max_workers=1) as pool,
            runs.collect_artifacts(self.root, run, ArtifactRange(0, 2)) as (reply, chunks),
        ):
            assert isinstance(reply, ArtifactPage)
            sent = next(chunks)
            self.assertEqual(sent, first_bytes[:ARTIFACT_CHUNK_BYTES])
            pool.submit(runs.store_artifact, self.root, run, late).result(timeout=3)
            self.assertEqual(runs.artifact_head(self.root, run), 3)
            self.assertEqual(reply.head, 2)
            self.assertEqual(
                [(e.ordinal, e.descriptor.path) for e in reply.entries],
                [(0, first.name), (1, second.name)],
            )
        # Leave the context with a partially consumed output. Its remaining bytes
        # are detached from the closed SQLite snapshot and preserve the old reply.
        self.assertEqual(sent + b"".join(chunks), first_bytes + b"second")
        reopened = self.open_backend(self.root).runs
        reopened.store_artifact(self.root, run, first)
        self.assertEqual(reopened.artifact_head(self.root, run), 3)
        with reopened.collect_artifacts(self.root, run, ArtifactRange(1, 3, limit=1)) as (
            after,
            chunks,
        ):
            assert isinstance(after, ArtifactPage)
            self.assertEqual(after.entries, reply.entries[1:])
            self.assertEqual(b"".join(chunks), b"second")
        with reopened.collect_artifacts(self.root, run, ArtifactRange(2, 3)) as (third, chunks):
            assert isinstance(third, ArtifactPage)
            self.assertEqual(third.entries[0].ordinal, 2)
            self.assertEqual(third.entries[0].descriptor.path, late.name)
            self.assertEqual(b"".join(chunks), b"late")
        with database(self.root) as db:
            rows = db.execute(
                """SELECT artifact_id,ordinal,path FROM artifacts
                   WHERE run_id=? ORDER BY ordinal""",
                (run,),
            ).fetchall()
            self.assertEqual(
                [row[1:] for row in rows], [(0, first.name), (1, second.name), (2, late.name)]
            )
            self.assertGreater(rows[1][0] - rows[0][0], 1)

    def test_live_collect_enforces_limits_and_defers_without_reading_body(self) -> None:
        run = self.fixture.init()["run_id"]
        runs = self.db.runs
        large = b"L" * (ARTIFACT_PAGE_BYTES + 1)
        runs.store_artifact(
            self.root,
            run,
            Artifact(f".factory/memory/history/{run}/oversized", "attachment", large),
        )
        with patch.object(artifacts, "original_bytes", side_effect=AssertionError("opened body")):
            for limit, expected in (
                (ArtifactRange(0, 1, byte_limit=len(large)), "Live artifact byte budget exceeded"),
                (ArtifactRange(0, 1, limit=ARTIFACT_PAGE_ITEMS + 1), "collection range or budget"),
            ):
                with (
                    self.assertRaisesRegex(Invalid, expected),
                    runs.collect_artifacts(self.root, run, limit),
                ):
                    self.fail("Oversized live budget was published")
            with runs.collect_artifacts(self.root, run, ArtifactRange(0, 1)) as (reply, chunks):
                assert isinstance(reply, ArtifactDeferred)
                self.assertEqual(reply.first.ordinal, 0)
                self.assertEqual(reply.first.descriptor.size, len(large))
                self.assertEqual(list(chunks), [])
        self.assertEqual(runs.artifact_head(self.root, run), 1)

    def test_live_collect_checks_digest_and_source_identity_before_publication(self) -> None:
        run = self.fixture.init()["run_id"]
        runs = self.db.runs
        artifact = Artifact(f".factory/memory/history/{run}/evidence", "attachment", b"original")
        runs.store_artifact(self.root, run, artifact)
        with database(self.root) as db:
            db.execute("UPDATE artifact_blobs SET body=?", (b"changed!",))
        with (
            self.assertRaisesRegex(Invalid, "digest mismatch"),
            runs.collect_artifacts(self.root, run, ArtifactRange(0, 1)),
        ):
            self.fail("Unverified body was published")
        with database(self.root) as db:
            db.execute("UPDATE artifact_blobs SET body=?", (b"original",))

        calls = 0

        def replace_before_last_check(path: Path) -> tuple[int, int] | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                path.rename(path.with_name("replaced.sqlite3"))
                path.touch()
            return artifact_file(path)

        with (
            patch.object(
                sqlite_run_repository, "artifact_file", side_effect=replace_before_last_check
            ),
            self.assertRaisesRegex(Invalid, "Artifact source changed"),
            runs.collect_artifacts(self.root, run, ArtifactRange(0, 1)),
        ):
            self.fail("Replaced source was published")
        self.assertEqual(calls, 2)
