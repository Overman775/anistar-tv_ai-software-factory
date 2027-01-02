"""One checkout's workflow state, Teacher outbox and packet receipts."""

import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from factory.database.sqlite import graph_state
from factory.database.sqlite.adapter import WORKFLOW_DATABASE, workflow_database_path
from factory.database.sqlite.artifacts import Artifact, put
from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.runtime.contracts import State
from factory.runtime.observability import export_policy
from factory.runtime.scheduling.claim_policy import shared_readiness
from factory.runtime.state_io import parse_state
from factory.runtime.workflow_core import Invalid, require

DATABASE = WORKFLOW_DATABASE
database_path = workflow_database_path


def _configure_collection(db: sqlite3.Connection, root: Path) -> None:
    from factory.isolated_runs.binding import binding_config, control_directory, source_binding

    binding = source_binding(root)
    direct = control_directory() is None and export_policy.enabled(root)
    source_id = None
    source_allowed = False
    if (
        binding is not None
        and binding.profile_id is not None
        and binding.collection is not None
        and binding.worker_scope is not None
        and binding.worker_scope.address.run_id == binding.run_id
    ):
        source_id = binding.collection.identity(binding.worker_scope, binding.profile_id)
        source_allowed = binding.collection.allowed and (
            export_policy.collection_available()
            if binding.detached_runtime_sha256 is not None
            else export_policy.collection_at(binding_config(binding))
        )
    db.execute(
        """CREATE TEMP TABLE otlp_policy AS SELECT
        ? AS direct,? AS run_id,? AS profile_id,? AS binding_id,? AS source_allowed""",
        (
            direct,
            binding.run_id if binding is not None else None,
            binding.profile_id if binding is not None else None,
            source_id,
            source_allowed,
        ),
    )
    db.execute("""CREATE TEMP TRIGGER otlp_restrict_source AFTER UPDATE OF status ON main.runs
        WHEN NEW.sha256 IS NULL AND OLD.source_collection=1 AND NOT EXISTS (
            SELECT 1 FROM otlp_policy p WHERE p.run_id=NEW.run_id AND p.profile_id=NEW.project_id
            AND p.binding_id=NEW.collection_binding AND p.source_allowed=1)
        BEGIN UPDATE runs SET source_collection=0 WHERE run_id=NEW.run_id; END""")
    if direct:
        db.execute("""CREATE TEMP TRIGGER telemetry_run AFTER UPDATE OF sha256 ON main.runs
            WHEN NEW.origin='direct' AND NEW.otlp_eligible=1
                 AND NEW.sha256 IS NOT NULL AND OLD.sha256 IS NULL
            BEGIN INSERT INTO telemetry_feed(kind,ref,at,eligible)
            VALUES ('run',NEW.run_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1); END""")
    else:
        db.execute("""CREATE TEMP TRIGGER otlp_restrict_direct AFTER UPDATE OF status ON main.runs
            WHEN NEW.origin='direct' AND NEW.sha256 IS NULL AND OLD.otlp_eligible=1
            BEGIN UPDATE runs SET otlp_eligible=0 WHERE run_id=NEW.run_id; END""")


def direct_collection(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT direct FROM otlp_policy").fetchone()[0])


def host_collection(root: Path, config_path: str) -> bool:
    from factory.runtime.workflow_config import control_config_path

    return export_policy.collection_at(control_config_path(root, config_path))


def enqueue_trace(
    db: sqlite3.Connection,
    kind: Literal["run", "search", "teacher"],
    ref: str | int,
    *,
    at: str | None = None,
    event_id: str | None = None,
) -> None:
    db.execute(
        """INSERT INTO telemetry_feed(kind,ref,at,eligible,event_id)
        VALUES (?,?,coalesce(?,strftime('%Y-%m-%dT%H:%M:%fZ','now')),1,
        coalesce(?,lower(hex(randomblob(16)))))""",
        (kind, ref, at, event_id),
    )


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
def database(
    root: Path,
    *,
    timeout: float = 5,
    control: bool = False,
    header_timeout: float | None = None,
    initialize: bool = True,
) -> Iterator[sqlite3.Connection]:
    path = database_path(root, control=control)
    read_only = _READ_ONLY.get()
    create = initialize and not read_only
    try:
        preflight_recovery(
            path, SCHEMA, "workflow database", timeout, header_timeout=header_timeout
        )
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        mode = "ro" if read_only else "rwc" if create else "rw"
        source = f"{path.as_uri()}?mode={mode}"
        with closing(sqlite3.connect(source, timeout=timeout, uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            check_layout(db, SCHEMA, "workflow database", initialize=create)
            if db.in_transaction:
                db.commit()
            if not read_only:
                _configure_collection(db, root)
            yield db
    except sqlite3.Error as exc:
        event("database_failed", component="workflow_store", error_code=error_code(exc))
        raise Invalid(f"Workflow database: {exc}") from exc


def current_row(root: Path) -> tuple[str, str | None] | None:
    if not database_path(root).is_file():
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


_READY_QUEUE = """SELECT seq FROM worker_requests WHERE status='waiting' AND ready=1 AND pool=?
                 ORDER BY seq LIMIT ?"""


def shared_pool_available(
    db: sqlite3.Connection, root: Path, pool: str, profile_limit: int, dispatch: str
) -> bool:
    """Preview this ticket at its FIFO position without adding or granting a request."""
    limit = worker_limit(db, root, pool, profile_limit)
    row = db.execute(
        "SELECT seq,status FROM worker_requests WHERE dispatch_id=? AND pool=? AND source='shared'",
        (dispatch, pool),
    ).fetchone()
    if row is not None and row[1] != "waiting":
        return bool(row[1] == "granted")
    available = limit - pool_usage(db, pool)
    if available <= 0:
        return False
    position = row[0] if row else None
    earlier = db.execute(
        f"SELECT count(*) FROM ({_READY_QUEUE}) WHERE ? IS NULL OR seq < ?",
        (pool, available, position, position),
    ).fetchone()[0]
    return bool(earlier < available)


def worker_limit(db: sqlite3.Connection, root: Path, pool: str, profile_limit: int) -> int:
    control = db.execute(
        "SELECT json_extract(record, '$.config_path') FROM isolated_runs ORDER BY seq LIMIT 1"
    ).fetchone()
    if control is not None:
        from factory.runtime.workflow_config import control_config_path, load_worker_limits

        config = control[0]
        require(isinstance(config, str), "Invalid controlling configuration")
        try:
            limits = load_worker_limits(control_config_path(root, config))
        except (OSError, ValueError) as exc:
            raise Invalid(f"Controlling configuration: {exc}") from exc
        require(pool in limits, f"Worker pool {pool} is missing from the controlling YAML")
        profile_limit = limits[pool]
    return profile_limit


def grant_waiters(db: sqlite3.Connection, pool: str, limit: int) -> None:
    available = limit - pool_usage(db, pool)
    if available > 0:
        db.execute(
            f"""UPDATE worker_requests SET status='granted',granted_at=COALESCE(granted_at,?)
                WHERE seq IN ({_READY_QUEUE})""",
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
    pool = attempt.get("pool")
    if pool is None:
        return
    dispatch = attempt["dispatch_id"]
    limit = worker_limit(db, root, pool, state["config"]["_limits"][pool])
    if not request_worker_slot(db, state["run_id"], dispatch, pool, "shared", limit):
        db.commit()
        raise Invalid("QUEUED_CAPACITY")
    db.execute(
        "UPDATE worker_requests SET status='attached' WHERE dispatch_id=? AND status='granted'",
        (dispatch,),
    )


def _settle_shared_waiters(db: sqlite3.Connection, root: Path, state: State) -> None:
    pending = db.execute(
        """SELECT dispatch_id,status,ready FROM worker_requests WHERE run_id=? AND source='shared'
        AND status IN ('waiting','granted')""",
        (state["run_id"],),
    ).fetchall()
    opportunities = shared_readiness(state, {row[0] for row in pending}) if pending else {}
    active = {
        attempt["dispatch_id"]
        for attempt in state["nodes"].values()
        if attempt["status"] in {"reserved", "running", "unknown"} and "dispatch_id" in attempt
    }
    for dispatch, status, ready in pending:
        if dispatch in active:
            continue
        if dispatch not in opportunities:
            db.execute(
                """UPDATE worker_requests SET status='released',ready=0,released_at=?
                WHERE dispatch_id=?""",
                (time.time(), dispatch),
            )
        elif opportunities[dispatch] != ready or (
            not opportunities[dispatch] and status == "granted"
        ):
            db.execute(
                "UPDATE worker_requests SET ready=?,status='waiting' WHERE dispatch_id=?",
                (opportunities[dispatch], dispatch),
            )
    pools = db.execute(
        "SELECT DISTINCT pool FROM worker_requests WHERE ready=1 AND status='waiting'"
    )
    for (pool,) in pools.fetchall():
        if pool in state["config"]["_limits"]:
            grant_waiters(db, pool, worker_limit(db, root, pool, state["config"]["_limits"][pool]))


def save(
    root: Path, state: State, *, create: bool = False, evidence: Iterable[Artifact] = ()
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
            state["origin"],
        )
        if create:
            shared = db.execute(
                """SELECT run_id FROM isolated_runs
                WHERE reserved=1 AND json_extract(record, '$.mode')='shared'"""
            ).fetchone()
            require(shared is None or shared[0] == state["run_id"], "Shared checkout is reserved")
            binding_id, source_allowed = db.execute(
                """SELECT p.binding_id,p.source_allowed FROM otlp_policy p
                WHERE p.run_id=? AND p.profile_id=? AND ?='managed'""",
                (state["run_id"], state["config"]["_project"]["data"]["id"], state["origin"]),
            ).fetchone() or (None, False)
            db.execute(
                """INSERT INTO runs(status,revision,workspace,summary,project_id,run_id,origin,current,
                otlp_eligible,collection_binding,source_collection) VALUES (?,?,?,?,?,?,?,1,?,?,?)""",
                (
                    *values,
                    state["origin"] == "direct" and direct_collection(db),
                    binding_id,
                    source_allowed,
                ),
            )
        else:
            require(
                db.execute(
                    "UPDATE runs SET status=?,revision=?,workspace=?,summary=?,project_id=? WHERE run_id=? AND origin=? AND current=1 AND sha256 IS NULL",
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


def retire_shared_requests(db: sqlite3.Connection, run: str) -> None:
    # Isolated workers require separate proof of cessation, even after the Ledger closes.
    db.execute(
        """UPDATE worker_requests SET status='released',ready=0,released_at=?
        WHERE run_id=? AND source='shared' AND status!='released'""",
        (time.time(), run),
    )


def clean(root: Path, run: str) -> None:
    with database(root) as db:
        require(
            db.execute(
                """UPDATE runs SET current=0 WHERE run_id=? AND current=1 AND origin='direct'
               AND sha256 IS NOT NULL AND status IN ('completed','cancelled')""",
                (run,),
            ).rowcount
            == 1,
            "Run is not terminal and current",
        )
        retire_shared_requests(db, run)
