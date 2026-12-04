"""SQLite registry for isolated runs in the controlling checkout."""

import time
from collections.abc import Callable, Sequence
from pathlib import Path
from sqlite3 import Connection

from factory.database.sqlite.workflow_db import DATABASE, database, pool_usage, read_only
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import Base, Request, Result, Run
from factory.runtime.workflow_core import Invalid, relative, require


def _find(db: Connection, run_id: str) -> Run | None:
    row = db.execute("SELECT record FROM isolated_runs WHERE run_id=?", (run_id,)).fetchone()
    return Run.model_validate_json(row[0]) if row else None


def _require_run(db: Connection, run_id: str) -> Run:
    run = _find(db, run_id)
    if run is None:
        raise Invalid(f"Unknown isolated run: {run_id}")
    return run


def _open(db: Connection) -> list[Run]:
    return [
        Run.model_validate_json(record)
        for (record,) in db.execute(
            "SELECT record FROM isolated_runs WHERE finished_at IS NULL ORDER BY seq"
        )
    ]


def _store(db: Connection, run: Run) -> None:
    record = Run.model_validate_json(run.model_dump_json())
    db.execute(
        "UPDATE isolated_runs SET record=? WHERE run_id=?", (record.model_dump_json(), run.id)
    )


class Registry:
    def __init__(self, root: Path):
        self.root = root

    def existing(self, request: Request, config_path: str) -> Run | None:
        """Check a retry without re-reading mutable checkout inputs."""
        if not relative(self.root, DATABASE).is_file():
            return None
        with read_only(), database(self.root) as db:
            return self._retry(db, request, config_path)

    @staticmethod
    def _retry(db: Connection, request: Request, config_path: str) -> Run | None:
        row = db.execute(
            "SELECT record FROM isolated_runs WHERE request_key=?", (request.key,)
        ).fetchone()
        if row is None:
            return None
        original = Run.model_validate_json(row[0])
        require(
            original.request == request and original.config_path == config_path,
            "Request key already belongs to different inputs",
        )
        return original

    def submit(self, request: Request, config_path: str, new: Callable[[], Run]) -> Run:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            if existing := self._retry(db, request, config_path):
                return existing
            if request.predecessor:
                _require_run(db, request.predecessor)
            run = new()
            control = db.execute("SELECT record FROM isolated_runs ORDER BY seq LIMIT 1").fetchone()
            if control:
                require(
                    Run.model_validate_json(control[0]).config_path == run.config_path,
                    "Use the controlling configuration already selected for this repository",
                )
            db.execute(
                "INSERT INTO isolated_runs(run_id,request_key,record) VALUES (?,?,?)",
                (run.id, request.key, run.model_dump_json()),
            )
            return run

    def get(self, run_id: str) -> Run:
        require(relative(self.root, DATABASE).is_file(), f"Unknown isolated run: {run_id}")
        with read_only(), database(self.root) as db:
            return _require_run(db, run_id)

    def list(self, *, open_only: bool = False) -> list[Run]:
        if not relative(self.root, DATABASE).is_file():
            return []
        with read_only(), database(self.root) as db:
            if open_only:
                return _open(db)
            return [
                Run.model_validate_json(record)
                for (record,) in db.execute("SELECT record FROM isolated_runs ORDER BY seq")
            ]

    def inferred_pr_base(self, run: Run) -> str | None:
        branch = run.source_branch
        if branch is None or run.predecessor is None:
            return branch
        with read_only(), database(self.root) as db:
            while run.predecessor is not None:
                run = _require_run(db, run.predecessor)
                if run.source_branch != branch:
                    return None
        return branch

    def pending_publication(self) -> Sequence[Run]:
        if not relative(self.root, DATABASE).is_file():
            return []
        with read_only(), database(self.root) as db:
            return [
                Run.model_validate_json(record)
                for (record,) in db.execute(
                    """SELECT record FROM isolated_runs
                    WHERE finished_at IS NOT NULL
                    AND json_extract(record, '$.result.outcome') = 'completed'
                    AND json_type(record, '$.request.delivery') = 'object'
                    AND json_extract(record, '$.delivery_error') IS NULL
                    AND json_extract(record, '$.requested_delivery_done') = 0
                    ORDER BY seq"""
                )
            ]

    def record_publication_failure(self, run_id: str, reason: str) -> None:
        self.change(
            run_id,
            lambda run: (
                run
                if run.requested_delivery_done
                else run.model_copy(update={"delivery_error": reason})
            ),
        )

    def change(self, run_id: str, update: Callable[[Run], Run]) -> Run:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            before = _require_run(db, run_id)
            after = update(before)
            if after != before:
                _store(db, after)
            return after

    def admit(self, limit: Callable[[str], int]) -> None:
        """Allocate one slot to the oldest ready request in a single transaction."""
        if not relative(self.root, DATABASE).is_file():
            return
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            active = _open(db)
            reserved = sum(run.reserved for run in active)
            for run in active:
                if run.reserved or run.result or run.operation != "queue":
                    continue
                candidate = self._candidate(db, run)
                if candidate.base is not None:
                    candidate = self._reserve(candidate, limit, reserved)
                if run != candidate:
                    _store(db, candidate)
                if candidate.reserved:
                    break

    @staticmethod
    def _candidate(db: Connection, run: Run) -> Run:
        if run.predecessor is None:
            return run
        parent = _require_run(db, run.predecessor)
        if (
            parent.finished_at is None
            or parent.result is None
            or parent.result.accepted_sha is None
        ):
            return run.model_copy(update={"reason": f"Waiting for accepted run {parent.id}"})
        return run.model_copy(
            update={"base": Base(commit=parent.result.accepted_sha, branch=run.source_branch)}
        )

    @staticmethod
    def _reserve(run: Run, limit: Callable[[str], int], slots: int) -> Run:
        try:
            maximum = limit(run.config_path)
        except (OSError, ValueError) as exc:
            return run.model_copy(update={"reason": str(exc)})
        if slots >= maximum:
            return run.model_copy(update={"reason": f"Run slots in use: {slots}/{maximum}"})
        return run.transition("admitted", reserved=True, admitted_at=time.time(), reason=None)

    def stop(self, run_id: str, reason: str) -> Run:
        def request_stop(run: Run) -> Run:
            if run.finished_at is not None or run.result or run.stop_reason:
                return run
            if not run.reserved:
                return run.transition(
                    "cancelled",
                    result=Result(outcome="cancelled", reason=reason),
                    stop_reason=reason,
                    finished_at=time.time(),
                )
            return run.model_copy(update={"stop_reason": reason})

        return self.change(run_id, request_stop)

    def retarget(self, run_id: str, new_parent: str) -> Run:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            require(
                run.operation == "queue" and not run.reserved and run.predecessor,
                "Only a waiting dependent run can change its predecessor",
            )
            require(run.finished_at is None, "Run is already closed")
            link: str | None = new_parent
            while link is not None:
                require(link != run_id, "Dependency would create a cycle")
                link = _require_run(db, link).predecessor
            revised = run.model_copy(
                update={
                    "predecessor": new_parent,
                    "base": None,
                    "reason": f"Waiting for {new_parent}",
                }
            )
            _store(db, revised)
            return revised

    def worker_lease(self, lease: Lease, limit: int) -> bool:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, lease.run_id)
            previous = db.execute(
                "SELECT run_id,pool,released FROM isolated_worker_leases WHERE dispatch_id=?",
                (lease.dispatch,),
            ).fetchone()
            if previous:
                require(previous[:2] == (lease.run_id, lease.pool), "Worker lease identity changed")
                return not previous[2]
            if not run.reserved or run.stop_reason or run.result:
                return False
            if pool_usage(db, lease.pool) >= limit:
                return False
            db.execute(
                "INSERT INTO isolated_worker_leases (dispatch_id,run_id,pool) VALUES (?,?,?)",
                (lease.dispatch, lease.run_id, lease.pool),
            )
            return True

    def release_workers(self, run_id: str, dispatches: Sequence[str]) -> None:
        if dispatches:
            with database(self.root) as db:
                db.executemany(
                    "UPDATE isolated_worker_leases SET released=1 WHERE run_id=? AND dispatch_id=?",
                    ((run_id, dispatch_id) for dispatch_id in dispatches),
                )

    def finalize(self, run_id: str) -> Run:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            if run.finished_at is not None:
                return run
            require(run.result is not None and run.archive is not None, "Run archive is missing")
            finished = run.model_copy(
                update={"reserved": False, "finished_at": time.time(), "reason": None}
            )
            _store(db, finished)
            db.execute("UPDATE isolated_worker_leases SET released=1 WHERE run_id=?", (run_id,))
            return finished
