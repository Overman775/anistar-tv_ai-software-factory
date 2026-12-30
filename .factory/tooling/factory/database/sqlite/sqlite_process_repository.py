"""Persist typed process states and receipts, with a separate store for new Review runs."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, cast

from factory.database.sqlite import graph_documents as docs
from factory.database.sqlite import review_db
from factory.database.sqlite.layout import layout_present, preflight_recovery, read_snapshot
from factory.database.sqlite.workflow_db import database, database_path, read_only
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA
from factory.maintenance import reservation
from factory.processes.records import Process, ProcessRun, ProcessState, project_usage
from factory.runtime.observability import export_policy
from factory.runtime.workflow_core import Invalid, graph_identity, require


def _review_exists(root: Path, run_id: str) -> bool:
    path = review_db.database_path(root)
    if not path.is_file():
        return False

    def inspect(db: sqlite3.Connection) -> bool:
        return (
            layout_present(db, REVIEW_SCHEMA, "Code Review database")
            and db.execute("SELECT 1 FROM process_runs WHERE run_id=?", (run_id,)).fetchone()
            is not None
        )

    try:
        preflight_recovery(path, REVIEW_SCHEMA, "Code Review database", 5)
        return read_snapshot(path, inspect, 5)
    except sqlite3.Error as exc:
        raise Invalid(f"Code Review database: {exc}") from exc


def _store(
    root: Path, run_id: str, *, write: bool = False
) -> AbstractContextManager[sqlite3.Connection]:
    if run_id.startswith("code-review-"):
        return review_db.database(root, write=write)
    return database(root)


def create(root: Path, run: ProcessRun) -> ProcessRun:
    store = (
        review_db.database(root, create=True) if run.process == "code-review" else database(root)
    )
    with reservation(root), store as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT process,subject_id FROM process_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()
        if row:
            require(
                row[0] == run.process
                and row[1] == graph_identity(["process-subject", run.subject]),
                "Intake request already binds another subject",
            )
        else:
            run.state.otlp_eligible = run.process in {
                "meta-retro",
                "self-improvement",
            } and export_policy.enabled(root)
            run.state.usage_archive, run.state.usage_gaps = project_usage(run)
            db.execute(
                """INSERT INTO process_runs
                (run_id,process,subject_id,definitions_id,handlers_id,state_id,revision,closed)
                VALUES (?,?,?,?,?,?,0,0)""",
                (
                    run.run_id,
                    run.process,
                    docs.write(db, "process-subject", run.subject),
                    docs.write(db, "process-definitions", run.definitions),
                    docs.write(db, "process-handlers", run.handlers),
                    docs.write(db, "process-state", run.state.model_dump()),
                ),
            )
    return get(root, run.run_id)


def exists(root: Path, run_id: str) -> bool:
    if run_id.startswith("code-review-"):
        return _review_exists(root, run_id)
    if not database_path(root).is_file():
        return False
    with read_only(), database(root) as db:
        return (
            db.execute("SELECT 1 FROM process_runs WHERE run_id=?", (run_id,)).fetchone()
            is not None
        )


def decode_run(db: sqlite3.Connection, row: tuple[Any, ...]) -> ProcessRun:
    run_id, process, subject, definitions, handlers, state, revision = row
    return ProcessRun.model_validate(
        {
            "run_id": run_id,
            "process": process,
            "subject": docs.read(db, "process-subject", subject),
            "definitions": docs.read(db, "process-definitions", definitions),
            "handlers": docs.read(db, "process-handlers", handlers),
            "state": docs.read(db, "process-state", state),
            "revision": revision,
        }
    )


_RUN = "run_id,process,subject_id,definitions_id,handlers_id,state_id,revision"


def get(root: Path, run_id: str) -> ProcessRun:
    with _store(root, run_id) as db:
        row = db.execute(f"SELECT {_RUN} FROM process_runs WHERE run_id=?", (run_id,)).fetchone()
        require(row is not None, "Unknown standalone run ID")
        assert row is not None
        return decode_run(db, row)


def open_processes(db: sqlite3.Connection) -> Iterator[ProcessRun]:
    for row in db.execute(f"SELECT {_RUN} FROM process_runs WHERE closed=0 ORDER BY run_id"):
        yield decode_run(db, row)


def inspect_processes(
    root: Path, process: Process, run_id: str | None
) -> list[tuple[ProcessRun, str | None]]:
    """Read the saved process and its last event in the same store snapshot."""
    review = process == "code-review"
    path = review_db.database_path(root) if review else database_path(root)
    if not path.is_file():
        return []

    def inspect(db: sqlite3.Connection) -> list[tuple[ProcessRun, str | None]]:
        if not layout_present(db, REVIEW_SCHEMA if review else SCHEMA, "Process database"):
            return []
        predicate, args = ("closed=0", ()) if run_id is None else ("run_id=?", (run_id,))
        return [
            (decode_run(db, row[:-1]), row[-1])
            for row in db.execute(
                f"""SELECT {_RUN}, (
                       SELECT event FROM process_transitions t
                        WHERE t.run_id=p.run_id AND t.revision=p.revision
                    )
                    FROM process_runs p
                    WHERE process=? AND {predicate} ORDER BY run_id""",
                (process, *args),
            )
        ]

    try:
        preflight_recovery(path, REVIEW_SCHEMA if review else SCHEMA, "Process database", 5)
        return read_snapshot(path, inspect, 5)
    except sqlite3.Error as exc:
        raise Invalid(f"Process database {path}: {exc}") from exc


def _process_result(db: sqlite3.Connection, key: str) -> dict[str, Any]:
    result = docs.read(db, "process-result", key)
    if not isinstance(result, dict):
        raise Invalid("Process result must be an object")
    return result


def receipt(root: Path, run_id: str, key: str, command: str) -> dict[str, Any] | None:
    with _store(root, run_id) as db:
        row = db.execute(
            "SELECT command,result_id FROM process_transitions WHERE run_id=? AND request_id=?",
            (run_id, key),
        ).fetchone()
        if row is None:
            return None
        require(command == row[0], "Request ID already binds different process input")
        return _process_result(db, row[1])


def _write_transition(
    db: sqlite3.Connection,
    root: Path,
    run: ProcessRun,
    key: str,
    command: str,
    event: str,
    result: dict[str, Any],
) -> None:
    if run.state.otlp_eligible:
        run.state.otlp_eligible = export_policy.enabled(root)
    run.state.usage_archive, run.state.usage_gaps = project_usage(run)
    state = docs.write(db, "process-state", run.state.model_dump())
    matched = db.execute(
        """UPDATE process_runs SET state_id=?,revision=revision+1,closed=?
        WHERE run_id=? AND process=? AND revision=? AND (closed=0 OR (process='code-review' AND ?))""",
        (
            state,
            int(run.state.terminal is not None),
            run.run_id,
            run.process,
            run.revision,
            event in {"reintake", "question", "raise-depth"},
        ),
    )
    require(matched.rowcount == 1, "Standalone run advanced or closed; reread its status")
    db.execute(
        """INSERT INTO process_transitions
        (run_id,revision,request_id,command,event,result_id,state_id) VALUES (?,?,?,?,?,?,?)""",
        (
            run.run_id,
            run.revision + 1,
            key,
            command,
            event,
            docs.write(db, "process-result", result),
            state,
        ),
    )
    # Disputed claims still need a feed event so projection can report their coverage.
    if run.state.terminal and run.state.otlp_eligible and next(run.state.usage(), None) is not None:
        db.execute(
            """INSERT INTO telemetry_feed(kind,ref,at,eligible,event_id)
               VALUES ('process_usage',?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1,?)""",
            (run.run_id, f"process-usage:{run.run_id}"),
        )


def save(
    root: Path,
    run: ProcessRun,
    key: str,
    command: str,
    event: str,
    result: dict[str, Any],
    *,
    predecessor: ProcessRun | None = None,
) -> None:
    with _store(root, run.run_id, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        _write_transition(db, root, run, key, command, event, result)
        if predecessor is not None:
            require(
                run.process == predecessor.process == "planning"
                and event == "publish"
                and run.state.terminal == "completed"
                and predecessor.state.terminal == "transferred",
                "Only an acknowledged Planning publication can close its predecessor",
            )
            _write_transition(
                db,
                root,
                predecessor,
                "transfer:" + graph_identity([run.run_id, key]),
                command,
                "transfer",
                result["transfer"],
            )


def history(root: Path, run_id: str) -> list[dict[str, Any]]:
    with _store(root, run_id) as db:
        return [
            {
                "revision": rev,
                "request": key,
                "event": event,
                "result": _process_result(db, result),
                "state_id": state,
            }
            for rev, key, event, result, state in db.execute(
                "SELECT revision,request_id,event,result_id,state_id FROM process_transitions WHERE run_id=? ORDER BY revision",
                (run_id,),
            )
        ]


def review_cycles(root: Path, scope: str) -> list[dict[str, Any]]:
    """Read frozen overview checkpoints from the same commits that accepted each report."""
    if not database_path(root).is_file():
        return []
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        rows = db.execute(
            """SELECT p.run_id,p.state_id,p.subject_id FROM process_runs p
               JOIN graph_documents d ON d.id=p.subject_id AND d.kind='process-subject'
               WHERE p.process='self-improvement' AND json_type(d.payload,'$.scope_key')='text'
                 AND json_extract(d.payload,'$.scope_key')=? ORDER BY p.rowid""",
            (scope,),
        )
        result = []
        for run_id, state_id, subject_id in rows:
            state = ProcessState.model_validate(docs.read(db, "process-state", state_id))
            subject = cast(dict[str, Any], docs.read(db, "process-subject", subject_id))
            result.append(
                {
                    "run_id": run_id,
                    "busy": not state.terminal and state.phase in {"intake", "retro"},
                    "accepted": state.facts.get("accepted", []),
                    "ignored": subject["ignored"],
                    "arrivals": subject["arrivals"],
                    "since": subject["since"],
                    "enumerated_sources": subject["enumerated_sources"],
                    "enumerated": subject["enumerated"],
                    "gaps": subject["source_gaps"],
                }
            )
        return result


def _review_inputs(db: sqlite3.Connection, scope: str) -> list[dict[str, Any]]:
    rows = db.execute(
        """SELECT d.id FROM graph_documents d
           WHERE d.kind='review-evidence' AND json_type(d.payload,'$.scope')='text'
             AND json_extract(d.payload,'$.scope')=?
           ORDER BY d.rowid""",
        (scope,),
    )
    return [
        {**cast(dict[str, Any], docs.read(db, "review-evidence", row[0])), "reference": row[0]}
        for row in rows
    ]


def review_evidence(root: Path, scope: str) -> list[dict[str, Any]]:
    if not database_path(root).is_file():
        return []
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        return _review_inputs(db, scope)


def add_review_evidence(root: Path, scope: str, request: str, data: dict[str, Any]) -> str:
    """Receive a referenced source without changing the source run or dispatching a worker."""
    with database(root) as db:
        db.execute("BEGIN IMMEDIATE")
        history = _review_inputs(db, scope)
        for item in history:
            if item["request"] == request:
                # The issuing Teacher may have resolved its question since the first receipt.
                original = {k: v for k, v in item["data"].items() if k != "teacher_event"}
                submitted = {k: v for k, v in data.items() if k != "teacher_event"}
                require(
                    graph_identity(original) == graph_identity(submitted),
                    "Evidence request ID already bound to another input",
                )
                return str(item["reference"])
        if data["kind"] != "incident":
            related = [
                i["data"]
                for i in history
                if (i["data"]["run_id"], i["data"]["key"]) == (data["run_id"], data["key"])
            ]
            if data["kind"] == "owner-answer":
                require(
                    related and related[-1]["kind"] == "owner-question",
                    "Question opening is not active",
                )
            else:
                require(not related, "Question opening key already used")
        # Both channels share this transaction order. Source timestamps may be backdated.
        native_before = db.execute(
            "SELECT COALESCE(MAX(id),0) FROM graph_records WHERE domain='run' AND collection='events'"
        ).fetchone()[0]
        return docs.write(
            db,
            "review-evidence",
            {
                "scope": scope,
                "request": request,
                "received": time.time(),
                "native_before": native_before,
                "data": data,
            },
        )


def review_request(
    root: Path, request: str, authority: str, *, active_run: str | None = None
) -> str | None:
    """Bind a second chat's request to the existing cycle across a lost response and completion."""
    with database(root) as db:
        db.execute("BEGIN IMMEDIATE" if active_run else "BEGIN")
        rows = db.execute(
            """SELECT d.id FROM graph_documents d WHERE d.kind='review-request'
               AND json_type(d.payload,'$.request')='text' AND json_extract(d.payload,'$.request')=?""",
            (request,),
        ).fetchmany(2)
        require(len(rows) <= 1, "Request ID has multiple Review bindings")
        if rows:
            prior = cast(dict[str, Any], docs.read(db, "review-request", rows[0][0]))
            require(prior["authority"] == authority, "Request ID already binds different authority")
            run = prior.get("run")
            require(isinstance(run, str), "Invalid Review request binding")
            return cast(str, run)
        if active_run:
            docs.write(
                db,
                "review-request",
                {"request": request, "authority": authority, "run": active_run},
            )
        return active_run
