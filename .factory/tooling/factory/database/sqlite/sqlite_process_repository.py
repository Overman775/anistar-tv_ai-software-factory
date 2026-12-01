"""Persist typed process states and receipts, with a separate store for new Review runs."""

import json
import sqlite3
import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, cast

from factory.database.sqlite import graph_documents as docs
from factory.database.sqlite import review_db
from factory.database.sqlite.layout import layout_present, read_snapshot
from factory.database.sqlite.workflow_db import database
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA
from factory.processes.records import ProcessRun
from factory.runtime.observability import export_policy
from factory.runtime.workflow_core import Invalid, graph_identity, relative, require
from factory.runtime.workspace import controlling_checkout


def _review_exists(root: Path, run_id: str) -> bool:
    path = relative(controlling_checkout(root), review_db.DATABASE).absolute()
    if not path.is_file():
        return False

    def inspect(db: sqlite3.Connection) -> bool:
        return (
            layout_present(db, REVIEW_SCHEMA, "Code Review database")
            and db.execute("SELECT 1 FROM process_runs WHERE run_id=?", (run_id,)).fetchone()
            is not None
        )

    try:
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
    with store as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT subject_id FROM process_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()
        if row:
            require(
                row[0] == graph_identity(["process-subject", run.subject]),
                "Intake request already binds another subject",
            )
        else:
            run.state.otlp_eligible = run.process in {
                "meta-retro",
                "self-improvement",
            } and export_policy.enabled(root)
            db.execute(
                "INSERT INTO process_runs VALUES (?,?,?,?,?,?,0,0)",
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
    with database(root) as db:
        return (
            db.execute("SELECT 1 FROM process_runs WHERE run_id=?", (run_id,)).fetchone()
            is not None
        )


def get(root: Path, run_id: str) -> ProcessRun:
    with _store(root, run_id) as db:
        row = db.execute(
            "SELECT process,subject_id,definitions_id,handlers_id,state_id,revision FROM process_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        require(row is not None, "Unknown standalone run ID")
        assert row is not None
        return ProcessRun.model_validate(
            {
                "run_id": run_id,
                "process": row[0],
                "subject": docs.read(db, "process-subject", row[1]),
                "definitions": docs.read(db, "process-definitions", row[2]),
                "handlers": docs.read(db, "process-handlers", row[3]),
                "state": docs.read(db, "process-state", row[4]),
                "revision": row[5],
            }
        )


def receipt(root: Path, run_id: str, key: str, command: str) -> dict[str, Any] | None:
    with _store(root, run_id) as db:
        row = db.execute(
            "SELECT command,result_id FROM process_transitions WHERE run_id=? AND request_id=?",
            (run_id, key),
        ).fetchone()
        if row is None:
            return None
        require(command == row[0], "Request ID already binds different process input")
        return cast(dict[str, Any], docs.read(db, "process-result", row[1]))


def save(
    root: Path, run: ProcessRun, key: str, command: str, event: str, result: dict[str, Any]
) -> None:
    with _store(root, run.run_id, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        if run.state.otlp_eligible:
            run.state.otlp_eligible = export_policy.enabled(root)
        measurements = list(run.state.usage())
        if measurements:
            run.state.usage_archive = json.dumps(
                [item.model_dump(mode="json", exclude_none=True) for item in measurements],
                separators=(",", ":"),
            )
        state = docs.write(db, "process-state", run.state.model_dump())
        matched = db.execute(
            "UPDATE process_runs SET state_id=?,revision=revision+1,closed=? WHERE run_id=? AND revision=? AND (closed=0 OR (process='code-review' AND ?))",
            (
                state,
                int(run.state.terminal is not None),
                run.run_id,
                run.revision,
                event in {"reintake", "question", "raise-depth"},
            ),
        )
        require(matched.rowcount == 1, "Standalone run advanced or closed; reread its status")
        db.execute(
            "INSERT INTO process_transitions VALUES (?,?,?,?,?,?,?)",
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
        if run.state.terminal and run.state.otlp_eligible and measurements:
            db.execute(
                """INSERT INTO telemetry_feed(kind,ref,at,eligible,event_id)
                   VALUES ('process_usage',?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),1,?)""",
                (run.run_id, f"process-usage:{run.run_id}"),
            )


def history(root: Path, run_id: str) -> list[dict[str, Any]]:
    with _store(root, run_id) as db:
        return [
            {
                "revision": rev,
                "request": key,
                "event": event,
                "result": docs.read(db, "process-result", result),
                "state_id": state,
            }
            for rev, key, event, result, state in db.execute(
                "SELECT revision,request_id,event,result_id,state_id FROM process_transitions WHERE run_id=? ORDER BY revision",
                (run_id,),
            )
        ]


def review_cycles(root: Path, scope: str) -> list[dict[str, Any]]:
    """Read frozen overview checkpoints from the same commits that accepted each report."""
    with database(root) as db:
        db.execute("BEGIN")
        rows = db.execute(
            """SELECT p.run_id,p.state_id,p.subject_id FROM process_runs p
               JOIN graph_document_fields f ON f.document_id=p.subject_id
               WHERE p.process='self-improvement' AND f.parent=0 AND f.name='scope_key'
                 AND f.value=? ORDER BY p.rowid""",
            (scope,),
        )
        result = []
        for run_id, state_id, subject_id in rows:
            state = cast(dict[str, Any], docs.read(db, "process-state", state_id))
            subject = cast(dict[str, Any], docs.read(db, "process-subject", subject_id))
            result.append(
                {
                    "run_id": run_id,
                    "busy": not state["terminal"] and state["phase"] in {"intake", "retro"},
                    "accepted": state["facts"].get("accepted", []),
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
        """SELECT d.id FROM graph_documents d JOIN graph_document_fields f ON f.document_id=d.id
           WHERE d.kind='review-evidence' AND f.parent=0 AND f.name='scope' AND f.value=?
           ORDER BY d.rowid""",
        (scope,),
    )
    return [
        {**cast(dict[str, Any], docs.read(db, "review-evidence", row[0])), "reference": row[0]}
        for row in rows
    ]


def review_evidence(root: Path, scope: str) -> list[dict[str, Any]]:
    with database(root) as db:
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
                require(original == submitted, "Evidence request ID already bound to another input")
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
        row = db.execute(
            """SELECT d.id FROM graph_documents d JOIN graph_document_fields f ON f.document_id=d.id
               WHERE d.kind='review-request' AND f.parent=0 AND f.name='request' AND f.value=?""",
            (request,),
        ).fetchone()
        if row:
            prior = cast(dict[str, Any], docs.read(db, "review-request", row[0]))
            require(prior["authority"] == authority, "Request ID already binds different authority")
            return str(prior["run"])
        if active_run:
            docs.write(
                db,
                "review-request",
                {"request": request, "authority": authority, "run": active_run},
            )
        return active_run
