"""Local evidence of lesson retrieval, worker reports and Teacher decisions."""

import sqlite3
import sys
from pathlib import Path

from factory.database.sqlite import workflow_db
from factory.database.sqlite.lesson_hits import read_hits
from factory.database.sqlite.sqlite_teacher_job_repository import load_job
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.runtime.knowledge.lesson_trace_repository import (
    ApplicationRow,
    LessonTrace,
    SearchHit,
    SearchRow,
    TeacherRow,
)
from factory.runtime.workflow_core import digest, require

SEARCH_FIELDS = (
    "id",
    "at",
    "run_id",
    "node_id",
    "dispatch_id",
    "elapsed_ms",
    "status",
    "query_sha256",
    "error_type",
)


def record_search(
    root: Path,
    run_id: str | None,
    dispatch_id: str | None,
    query: str,
    elapsed: int,
    matches: list[SearchHit],
    error: str | None,
    catalog_sha256: str | None = None,
) -> None:
    try:
        # Allow a cold header reader to start without extending the SQLite lock wait.
        with workflow_db.database(root, timeout=0.2, header_timeout=1) as db:
            db.execute("BEGIN IMMEDIATE")
            standalone = run_id is None and dispatch_id is None
            node = None
            direct = False
            source = False
            if not standalone:
                owner = db.execute(
                    """SELECT n.node_id,r.origin='direct' AND r.otlp_eligible,
                              r.source_collection AND p.source_allowed AND p.run_id=r.run_id
                              AND p.profile_id=r.project_id AND p.binding_id=r.collection_binding
                       FROM runs r JOIN graph_attempts n ON n.run_id=r.run_id
                       CROSS JOIN otlp_policy p
                       WHERE r.run_id=? AND r.current=1 AND r.sha256 IS NULL
                       AND n.status IN ('reserved','running') AND n.dispatch_id=? LIMIT 1""",
                    (run_id, dispatch_id),
                ).fetchone()
                if owner:
                    node, direct, source = owner
                else:
                    print(
                        "Unknown lesson-search assignment; recorded without attribution",
                        file=sys.stderr,
                    )
                    run_id = dispatch_id = None
            search, at = db.execute(
                """INSERT INTO lesson_searches(run_id,node_id,dispatch_id,elapsed_ms,status,
                   query_sha256,error_type,source_collection) VALUES (?,?,?,?,?,?,?,?) RETURNING id,at""",
                (
                    run_id,
                    node,
                    dispatch_id,
                    elapsed,
                    "error" if error else "hit" if matches else "miss",
                    digest(query.strip().encode()),
                    error,
                    bool(source),
                ),
            ).fetchone()
            if (standalone or direct) and workflow_db.direct_collection(db):
                workflow_db.enqueue_trace(db, "search", search, at=at)
            db.executemany(
                "INSERT INTO lesson_hits VALUES (?,?,?,?,?)",
                [
                    (search, i, hit["id"], hit["scope"], hit["revision"])
                    for i, hit in enumerate(matches)
                ],
            )
            wording = query.strip()
            if (
                node is not None
                and catalog_sha256
                and 0 < len(wording) <= 512
                and "\x00" not in wording
            ):
                db.execute(
                    "INSERT INTO lesson_search_evidence(search_id,query,catalog_sha256) VALUES (?,?,?)",
                    (search, wording, catalog_sha256),
                )
        event(
            "lesson_search_recorded",
            run_id=run_id,
            dispatch_id=dispatch_id,
            node_id=node,
            outcome="error" if error else "hit" if matches else "miss",
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        event("lesson_trace_unavailable", error_code=error_code(exc))
        print("Lesson search telemetry unavailable", file=sys.stderr)


def read_trace(root: Path, run: str | None, limit: int) -> LessonTrace:
    require(1 <= limit <= 200, "Limit must be between 1 and 200")
    result = LessonTrace(run_id=run)
    if not workflow_db.database_path(root).is_file():
        require(run is None, "Unknown run")
        return result
    where = """ WHERE (run_id IS NULL OR run_id IN (
        SELECT run_id FROM closed_runs
        UNION ALL SELECT run_id FROM runs WHERE current=1 AND status='active' AND sha256 IS NULL
    ))"""
    if run:
        where += " AND run_id=?"
    args = (run,) if run else ()
    with workflow_db.database(root) as db:
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        if run:
            require(db.execute("SELECT 1 FROM runs WHERE run_id=?", args).fetchone(), "Unknown run")
        result.search_counts.update(
            db.execute(
                "SELECT status,count(*) FROM lesson_searches" + where + " GROUP BY status", args
            )
        )
        for row in db.execute(
            f"SELECT {','.join(SEARCH_FIELDS)} FROM lesson_searches"
            + where
            + " ORDER BY id DESC LIMIT ?",
            (*args, limit),
        ):
            result.searches.append(
                SearchRow.model_validate({**dict(row), "matches": read_hits(db, row["id"])})
            )
        for row in db.execute(
            "SELECT *,count(*) OVER () AS total FROM lesson_applications"
            + where
            + " ORDER BY report_id DESC,lesson_id LIMIT ?",
            (*args, limit),
        ):
            fields = dict(row)
            result.reported_applications = fields.pop("total")
            result.applications.append(ApplicationRow.model_validate(fields))
        teacher_where = " WHERE kind='accept' AND incident=?" if run else ""
        states = """CASE WHEN cancelled_by IS NOT NULL THEN 'cancelled'
                    WHEN done=1 THEN 'completed' WHEN waiting_for IS NOT NULL
                    THEN 'waiting' ELSE 'pending' END"""
        result.teacher_counts = dict(
            db.execute(
                "SELECT " + states + ",count(*) FROM teacher_jobs" + teacher_where + " GROUP BY 1",
                args,
            )
        )
        for row in db.execute(
            "SELECT id,created_at,updated_at,"
            + states
            + """ AS status,
                kind AS kind, CASE WHEN delete_target IS NOT NULL
                THEN 'delete' ELSE operation END AS operation,
                CASE WHEN kind='accept' THEN incident END AS run_id,
                resolution AS reason
                FROM teacher_jobs"""
            + teacher_where
            + " ORDER BY updated_at DESC,id LIMIT ?",
            (*args, limit),
        ):
            result.teacher.append(
                TeacherRow.model_validate({**dict(row), "changes": load_job(db, row["id"]).changes})
            )
    return result
