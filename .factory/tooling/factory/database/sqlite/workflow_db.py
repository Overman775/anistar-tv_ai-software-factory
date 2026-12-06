"""One checkout's workflow state, Teacher outbox and packet receipts."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from factory.database.sqlite import graph_state
from factory.database.sqlite.artifacts import Artifact, put
from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.runtime.contracts import State
from factory.runtime.observability import export_policy
from factory.runtime.scheduling.attempt_graph import assignment_ticket
from factory.runtime.state_io import parse_state
from factory.runtime.workflow_core import Invalid, relative, require

DATABASE = ".factory/memory/workflow.sqlite3"


def _configure_collection(db: sqlite3.Connection, enabled: bool) -> None:
    """Store committed source references in delivery order, never duplicate source payloads."""
    for table, key, changed in (("runs", "run_id", "status"), ("teacher_jobs", "id", "done")):
        # Eligibility follows the whole lifecycle. A dev-created or mixed run stays local.
        if enabled:
            db.execute(f"""CREATE TEMP TRIGGER otlp_begin_{table} AFTER INSERT ON main.{table}
                BEGIN UPDATE {table} SET otlp_eligible=1 WHERE {key}=NEW.{key}; END""")
        else:
            db.execute(f"""CREATE TEMP TRIGGER otlp_exclude_{table} AFTER UPDATE OF {changed} ON main.{table}
                WHEN OLD.otlp_eligible=1
                BEGIN UPDATE {table} SET otlp_eligible=0 WHERE {key}=NEW.{key}; END""")
    if not enabled:
        return
    now = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
    for kind, table, transition, condition, ref, at in (
        (
            "run",
            "runs",
            "UPDATE OF sha256",
            "NEW.otlp_eligible=1 AND NEW.sha256 IS NOT NULL AND OLD.sha256 IS NULL",
            "NEW.run_id",
            now,
        ),
        (
            "search",
            "lesson_searches",
            "INSERT",
            "NEW.run_id IS NULL OR EXISTS (SELECT 1 FROM runs WHERE run_id=NEW.run_id AND otlp_eligible=1)",
            "NEW.id",
            "NEW.at",
        ),
        (
            "teacher",
            "teacher_jobs",
            "UPDATE OF done",
            "NEW.otlp_eligible=1 AND NEW.done=1 AND OLD.done=0",
            "NEW.id",
            "NEW.updated_at",
        ),
    ):
        uid = "lower(hex(randomblob(16)))"
        if kind == "teacher":
            # A pending run finalizer already has a local observation ID.
            uid = f"CASE WHEN NEW.kind='accept' THEN 'teacher:' || NEW.id ELSE {uid} END"
        db.execute(f"""CREATE TEMP TRIGGER telemetry_{kind} AFTER {transition} ON main.{table}
            WHEN {condition} BEGIN INSERT INTO telemetry_feed(kind,ref,at,eligible,event_id)
            VALUES ('{kind}',{ref},{at},1,{uid}); END""")


_READ_ONLY = ContextVar("workflow_read_only", default=False)


@contextmanager
def read_only() -> Iterator[None]:
    """Prevent workflow reads from creating a database during preview."""
    token = _READ_ONLY.set(True)
    try:
        yield
    finally:
        _READ_ONLY.reset(token)


@contextmanager
def database(root: Path, *, timeout: float = 5) -> Iterator[sqlite3.Connection]:
    path = relative(root, DATABASE)
    read_only = _READ_ONLY.get()
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        relative(root, DATABASE + suffix)
    try:
        if not read_only:
            preflight_recovery(path, SCHEMA, "workflow database", timeout)
        mode = "ro" if read_only else "rwc"
        source = f"{path.as_uri()}?mode={mode}"
        with closing(sqlite3.connect(source, timeout=timeout, uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            check_layout(db, SCHEMA, "workflow database", initialize=not read_only)
            if db.in_transaction:
                db.commit()
            if not read_only:
                _configure_collection(db, export_policy.enabled(root))
            yield db
    except sqlite3.Error as exc:
        event("database_failed", component="workflow_store", error_code=error_code(exc))
        raise Invalid(f"Workflow database: {exc}") from exc


def current_row(root: Path) -> tuple[str, str | None] | None:
    if not relative(root, DATABASE).is_file():
        return None
    with database(root) as db:
        row = db.execute("SELECT run_id,sha256 FROM runs WHERE current=1").fetchone()
        return (row[0], row[1]) if row else None


def pool_usage(db: sqlite3.Connection, pool: str) -> int:
    (used,) = db.execute(
        """SELECT
        (SELECT count(*) FROM worker_requests WHERE pool=? AND status='granted') +
        (SELECT count(*) FROM graph_attempts a JOIN runs r USING(run_id)
         WHERE r.current=1 AND r.status='active' AND a.pool=?
         AND a.status IN ('reserved','running','unknown'))""",
        (pool, pool),
    ).fetchone()
    return int(used)


def shared_pool_available(
    db: sqlite3.Connection, root: Path, pool: str, profile_limit: int
) -> bool:
    return pool_usage(db, pool) < worker_limit(db, root, pool, profile_limit) or bool(
        db.execute(
            """SELECT 1 FROM worker_requests w JOIN runs r USING(run_id)
            WHERE r.current=1 AND r.status='active' AND w.pool=? AND w.source='shared'
            AND w.status='granted' LIMIT 1""",
            (pool,),
        ).fetchone()
    )


def worker_limit(db: sqlite3.Connection, root: Path, pool: str, profile_limit: int) -> int:
    control = db.execute(
        "SELECT json_extract(record, '$.config_path') FROM isolated_runs ORDER BY seq LIMIT 1"
    ).fetchone()
    if control is not None:
        from factory.runtime.workflow_config import load_worker_limits

        config = control[0]
        require(
            isinstance(config, str) and Path(config).is_relative_to(".factory"),
            "Invalid controlling configuration",
        )
        try:
            limits = load_worker_limits(relative(root, config))
        except (OSError, ValueError) as exc:
            raise Invalid(f"Controlling configuration: {exc}") from exc
        require(pool in limits, f"Worker pool {pool} is missing from the controlling YAML")
        profile_limit = limits[pool]
    return profile_limit


def grant_waiters(db: sqlite3.Connection, pool: str, limit: int) -> None:
    available = limit - pool_usage(db, pool)
    if available > 0:
        db.execute(
            """UPDATE worker_requests SET status='granted',granted_at=COALESCE(granted_at,?) WHERE seq IN (
                SELECT seq FROM worker_requests WHERE status='waiting' AND ready=1 AND pool=?
                ORDER BY seq LIMIT ?
            )""",
            (time.time(), pool, available),
        )


def request_worker_slot(
    db: sqlite3.Connection,
    run_id: str,
    dispatch: str,
    pool: str,
    source: str,
    limit: int,
) -> bool:
    db.execute(
        """INSERT OR IGNORE INTO worker_requests(dispatch_id,run_id,pool,source,requested_at)
        VALUES (?,?,?,?,?)""",
        (dispatch, run_id, pool, source, time.time()),
    )
    row = db.execute(
        "SELECT run_id,pool,source,status FROM worker_requests WHERE dispatch_id=?",
        (dispatch,),
    ).fetchone()
    require(
        row is not None and row[:3] == (run_id, pool, source), "Worker request identity changed"
    )
    assert row is not None
    if row[3] != "waiting":
        return bool(row[3] == "granted")
    db.execute("UPDATE worker_requests SET ready=1 WHERE dispatch_id=?", (dispatch,))
    grant_waiters(db, pool, limit)
    return bool(
        db.execute(
            "SELECT 1 FROM worker_requests WHERE dispatch_id=? AND status='granted'",
            (dispatch,),
        ).fetchone()
    )


def _guard_shared_claim(db: sqlite3.Connection, root: Path, state: State) -> None:
    events = state["events"]
    if state.get("isolated_workers") or not events or events[-1]["event"] != "reserved":
        return
    node = events[-1]["node"]
    attempt = state["nodes"][node]
    pool, dispatch = attempt["pool"], attempt["dispatch_id"]
    limit = worker_limit(db, root, pool, state["config"]["_limits"][pool])
    if not request_worker_slot(db, state["run_id"], dispatch, pool, "shared", limit):
        db.commit()
        raise Invalid("QUEUED_CAPACITY")
    db.execute(
        "UPDATE worker_requests SET status='attached' WHERE dispatch_id=? AND status='granted'",
        (dispatch,),
    )


def _settle_shared_waiters(db: sqlite3.Connection, root: Path, state: State) -> None:
    possible = {
        assignment_ticket(state["run_id"], state["revision"], node, attempt["attempt"] + 1)
        for node, attempt in state["nodes"].items()
        if attempt["status"] == "pending"
    }
    paused = bool(state.get("pause_reason"))
    for dispatch, status in db.execute(
        """SELECT dispatch_id,status FROM worker_requests WHERE run_id=? AND source='shared'
        AND status IN ('waiting','granted')""",
        (state["run_id"],),
    ).fetchall():
        if dispatch not in possible:
            db.execute(
                "UPDATE worker_requests SET status='released' WHERE dispatch_id=?", (dispatch,)
            )
        elif paused or status == "waiting":
            db.execute(
                "UPDATE worker_requests SET ready=?,status='waiting' WHERE dispatch_id=?",
                (not paused, dispatch),
            )
    pools = db.execute(
        "SELECT DISTINCT pool FROM worker_requests WHERE ready=1 AND status='waiting'"
    )
    for (pool,) in pools.fetchall():
        if pool in state["config"]["_limits"]:
            grant_waiters(db, pool, worker_limit(db, root, pool, state["config"]["_limits"][pool]))


def save(
    root: Path, state: State, *, create: bool = False, evidence: tuple[Artifact, ...] = ()
) -> None:
    state = parse_state(state)
    with database(root) as db:
        db.execute("BEGIN IMMEDIATE")
        if not create:
            _guard_shared_claim(db, root, state)
        values = (
            state["status"],
            state["revision"],
            state["workspace"],
            state.get("summary"),
            state["config"]["_project"]["data"]["id"],
            state["run_id"],
        )
        if create:
            db.execute(
                "INSERT INTO runs(status,revision,workspace,summary,project_id,run_id,current) VALUES (?,?,?,?,?,?,1)",
                values,
            )
        else:
            require(
                db.execute(
                    "UPDATE runs SET status=?,revision=?,workspace=?,summary=?,project_id=? WHERE run_id=? AND current=1 AND sha256 IS NULL",
                    values,
                ).rowcount
                == 1,
                "Run is not current",
            )
        graph_state.write(db, state)
        if not create and not state.get("isolated_workers"):
            _settle_shared_waiters(db, root, state)
        for item in evidence:
            put(db, state["run_id"], item)


def clean(root: Path, run: str) -> None:
    with database(root) as db:
        require(
            db.execute(
                "UPDATE runs SET current=0 WHERE run_id=? AND current=1 AND sha256 IS NOT NULL AND status IN ('completed','cancelled')",
                (run,),
            ).rowcount
            == 1,
            "Run is not terminal and current",
        )
        db.execute("UPDATE worker_requests SET status='released' WHERE run_id=?", (run,))
