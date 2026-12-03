"""Verify and publish a working environment's terminal journal on the host."""

import sqlite3
from contextlib import closing
from pathlib import Path

from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_state,
    sqlite_teacher_job_repository,
)
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.sqlite_history_repository import _inventory
from factory.database.sqlite.workflow_db import database
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.runtime.workflow_core import require


def publish(root: Path, path: Path, run_id: str, source_branch: str | None) -> None:
    require(path.is_file() and not path.is_symlink(), "Isolated run journal is unavailable")
    with database(root) as db:
        db.execute("ATTACH DATABASE ? AS source_db", (path.as_uri() + "?mode=ro",))
        _publish(db, root, run_id, path, source_branch)


def _verify_artifacts(db: sqlite3.Connection, run_id: str, files: dict[str, str]) -> None:
    artifacts.verify_manifest(db, run_id, files)
    for document, kind in db.execute(
        "SELECT DISTINCT document_id,kind FROM artifacts WHERE run_id=? AND document_id IS NOT NULL",
        (run_id,),
    ):
        graph_documents.read(db, kind, document)


def _publish(
    db: sqlite3.Connection, root: Path, run_id: str, path: Path, source_branch: str | None
) -> None:
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT sha256 FROM source_db.runs WHERE run_id=?", (run_id,)).fetchone()
    require(row and row[0], "Isolated Implement journal is not sealed")
    assert row is not None
    digest = row[0]
    if previous := db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone():
        require(previous[0] == digest, "Host journal already has a different run with this ID")
        record = _inventory(db, run_id)
        _verify_artifacts(db, run_id, record.files)
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
        check_layout(source, SCHEMA, "isolated Implement journal")
        source.execute("BEGIN")
        record = _inventory(source, run_id)
        _verify_artifacts(source, run_id, record.files)
        if event_id := record.state.get("final_teacher_event"):
            event = sqlite_teacher_job_repository.load_job(source, event_id)
            expected_checkout = f"refs/heads/{source_branch}" if source_branch is not None else None
            require(event.checkout == expected_checkout, "Archived Teacher checkout changed")
            sqlite_teacher_job_repository.insert_event(db, event)
    db.execute(
        """INSERT INTO runs(run_id,status,revision,workspace,summary,project_id,current)
        SELECT run_id,status,revision,workspace,summary,project_id,0
        FROM source_db.runs WHERE run_id=?""",
        (run_id,),
    )
    graph_state.write(db, record.state)
    db.execute(
        """INSERT OR IGNORE INTO graph_documents
        SELECT d.* FROM source_db.graph_documents d JOIN source_db.artifacts a
        ON a.document_id=d.id WHERE a.run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT OR IGNORE INTO graph_document_fields
        SELECT f.* FROM source_db.graph_document_fields f JOIN source_db.artifacts a
        ON a.document_id=f.document_id WHERE a.run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT OR IGNORE INTO artifact_blobs
        SELECT b.* FROM source_db.artifact_blobs b JOIN source_db.artifacts a
        ON a.sha256=b.sha256 WHERE a.run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT INTO artifacts(run_id,path,kind,sha256,node_id,dispatch_id,document_id)
        SELECT run_id,path,kind,sha256,node_id,dispatch_id,document_id
        FROM source_db.artifacts WHERE run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT INTO report_lessons
        SELECT target.artifact_id,l.lesson_id,l.revision,l.result,l.outcome
        FROM source_db.report_lessons l JOIN source_db.artifacts source ON source.artifact_id=l.report_id
        JOIN artifacts target ON target.run_id=source.run_id AND target.path=source.path
        WHERE source.run_id=?""",
        (run_id,),
    )
    for (search,) in db.execute(
        "SELECT id FROM source_db.lesson_searches WHERE run_id=? ORDER BY id", (run_id,)
    ):
        copy = db.execute(
            """INSERT INTO lesson_searches(at,run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256,error_type)
            SELECT at,run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256,error_type
            FROM source_db.lesson_searches WHERE id=?""",
            (search,),
        ).lastrowid
        db.execute(
            """INSERT INTO lesson_hits
            SELECT ?,ordinal,lesson_id,scope,revision FROM source_db.lesson_hits WHERE search_id=?""",
            (copy, search),
        )
        db.execute(
            """INSERT INTO lesson_search_evidence
            SELECT ?,query,catalog_sha256 FROM source_db.lesson_search_evidence WHERE search_id=?""",
            (copy, search),
        )
    db.execute(
        "INSERT INTO sealed_artifacts SELECT * FROM source_db.sealed_artifacts WHERE run_id=?",
        (run_id,),
    )
    graph_state.verify_seal(db, run_id, digest)
    _verify_artifacts(db, run_id, record.files)
    db.execute(
        "INSERT INTO history_bindings VALUES (?,?,?)",
        (run_id, record.state["workspace"], str(root)),
    )
    db.execute("UPDATE runs SET sha256=? WHERE run_id=?", (digest, run_id))
