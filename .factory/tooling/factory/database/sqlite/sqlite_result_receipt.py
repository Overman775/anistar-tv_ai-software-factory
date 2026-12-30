"""Read transaction-bound Control result receipts from project SQLite storage."""

import json
import sqlite3

from factory.database.sqlite import graph_documents
from factory.database.sqlite.isolated_run_registry import _find, _receipt_authority
from factory.isolated_runs.archive_files import JournalEvidence, ResultReceipt, _private_start
from factory.isolated_runs.contracts import Run
from factory.runtime.workflow_core import require


def read_result_receipt(db: sqlite3.Connection, key: str) -> ResultReceipt:
    raw = graph_documents.read(db, "result-receipt", key)
    receipt = ResultReceipt.model_validate_json(json.dumps(raw))
    require(receipt.result_id == key, "Result receipt identity differs")
    return receipt


def bound_result(db: sqlite3.Connection, run: Run, result_id: str) -> ResultReceipt:
    require(
        run.result_id == result_id and run.observer_pending is None,
        "Result receipt identity differs or observation retirement is unproved",
    )
    owner, accepted = _receipt_authority(db, run)
    receipt = read_result_receipt(db, result_id)
    require(
        (receipt.owner, receipt.input, receipt.result, receipt.private_start)
        == (owner, accepted, run.result, _private_start(run)),
        "Accepted receipt is for another run or result",
    )
    return receipt


def operational_receipt(db: sqlite3.Connection, run_id: str, project: str) -> ResultReceipt:
    """Bind a public closed journal receipt inside the reader's project snapshot."""
    require(db.in_transaction, "Operational receipt requires a stable read transaction")
    row = db.execute(
        """SELECT r.sha256,r.teacher_seed_id FROM closed_runs c JOIN runs r USING(run_id)
           WHERE r.run_id=? AND r.project_id=? AND r.origin='managed'""",
        (run_id, project),
    ).fetchone()
    run = _find(db, run_id)
    require(
        row is not None and run is not None and run.result_id is not None,
        "Accepted project receipt is unavailable",
    )
    assert row is not None and run is not None and run.result_id is not None
    receipt = bound_result(db, run, run.result_id)
    require(
        isinstance(receipt.evidence, JournalEvidence)
        and (receipt.evidence.seal, receipt.evidence.teacher_seed_id) == tuple(row),
        "Accepted journal identity differs from its receipt",
    )
    return receipt
