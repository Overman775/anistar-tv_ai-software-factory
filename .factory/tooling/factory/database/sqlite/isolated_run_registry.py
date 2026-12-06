"""SQLite registry for isolated runs in the controlling checkout."""

import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from sqlite3 import Connection

from factory.database.sqlite.workflow_db import DATABASE, database, read_only, request_worker_slot
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import Base, Request, Result, Run, WaitSpan
from factory.isolated_runs.hosts import ConnectionKey, HostCapacity, HostTarget, capacities
from factory.isolated_runs.scheduler import Reachability, ServerState, slot_reason
from factory.runtime.workflow_core import Invalid, relative, require


class StaleCheckpoint(Invalid):
    """A reply belongs to an earlier run checkpoint."""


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

    def project_id(self, *, create: bool = False) -> str | None:
        if not create and not relative(self.root, DATABASE).is_file():
            return None
        if create:
            with database(self.root) as db:
                db.execute(
                    "INSERT OR IGNORE INTO isolated_project VALUES (1, ?)", (uuid.uuid4().hex,)
                )
                row = db.execute("SELECT project_id FROM isolated_project").fetchone()
        else:
            with read_only(), database(self.root) as db:
                row = db.execute("SELECT project_id FROM isolated_project").fetchone()
        return str(row[0]) if row else None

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
            if run.target is not None:
                db.execute(
                    "INSERT OR IGNORE INTO isolated_project VALUES (1, ?)", (uuid.uuid4().hex,)
                )
            return run

    def get(self, run_id: str) -> Run:
        require(relative(self.root, DATABASE).is_file(), f"Unknown isolated run: {run_id}")
        with read_only(), database(self.root) as db:
            return _require_run(db, run_id)

    def lookup(self, run_id: str) -> Run | None:
        if not relative(self.root, DATABASE).is_file():
            return None
        with read_only(), database(self.root) as db:
            return _find(db, run_id)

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
            after = _wait_checkpoint(before, update(before))
            if after != before:
                _store(db, after)
            return after

    def apply(self, observed: Run, update: Callable[[Run], Run]) -> Run:
        """Validate a response in the same transaction that applies its result."""

        def checked(current: Run) -> Run:
            if (
                current.stage != observed.stage
                or current.reserved != observed.reserved
                or current.finished_at != observed.finished_at
                or current.target != observed.target
                or current.resource_id != observed.resource_id
                or current.create_intent != observed.create_intent
                or current.start_attempt_id != observed.start_attempt_id
                or current.cleanup_requested != observed.cleanup_requested
                or current.delete_requested != observed.delete_requested
                or current.stop_reason != observed.stop_reason
            ):
                raise StaleCheckpoint(
                    "Isolated run changed while its environment was being checked"
                )
            return update(current)

        return self.change(observed.id, checked)

    def admit(
        self,
        limit: Callable[[str], int],
        reachability: Mapping[ConnectionKey, Reachability] | None = None,
    ) -> dict[ConnectionKey, HostTarget]:
        """Reserve eligible runs and return groups needing a transport check."""
        if not relative(self.root, DATABASE).is_file():
            return {}
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            active = _open(db)
            reserved = sum(run.reserved for run in active)
            server_slots = Counter(
                run.target.server for run in active if run.reserved and run.target is not None
            )
            registry_invalid = False
            if any(run.target is not None for run in active):
                try:
                    self._update_capacities(db, capacities(self.root))
                except Invalid:
                    registry_invalid = True
            probes: dict[ConnectionKey, HostTarget] = {}
            for run in active:
                if run.reserved or run.result or run.operation != "queue" or run.admission_blocked:
                    continue
                candidate = self._candidate(db, run)
                if candidate.base is not None:
                    target = candidate.target
                    server = (
                        self._server(db, target.server) if target is not None else ServerState()
                    )
                    if target is not None and registry_invalid:
                        server = ServerState(
                            capacity=HostCapacity(invalid=True), draining=server.draining
                        )
                    candidate = self._reserve(
                        candidate,
                        limit,
                        reserved,
                        server,
                        server_slots[target.server] if target is not None else 0,
                        reachability or {},
                        probes,
                    )
                if run != candidate:
                    candidate = _wait_checkpoint(run, candidate)
                    _store(db, candidate)
                if candidate.reserved:
                    reserved += 1
                    if candidate.target is not None:
                        server_slots[candidate.target.server] += 1
            return probes

    @staticmethod
    def _update_capacities(db: Connection, limits: Mapping[str, HostCapacity]) -> None:
        db.executemany(
            """INSERT INTO isolated_hosts(server,host_limit,bad_limit) VALUES (?,?,?)
            ON CONFLICT(server) DO UPDATE SET
            host_limit=excluded.host_limit,bad_limit=excluded.bad_limit""",
            ((server, limit.maximum, limit.invalid) for server, limit in limits.items()),
        )

    @staticmethod
    def _server(db: Connection, server: str) -> ServerState:
        row = db.execute(
            "SELECT host_limit,bad_limit,draining,generation FROM isolated_hosts WHERE server=?",
            (server,),
        ).fetchone()
        if row is None:
            return ServerState()
        return ServerState(HostCapacity(row[0], bool(row[1])), bool(row[2]), row[3])

    def server_state(self, target: HostTarget, *, draining: bool | None = None) -> ServerState:
        if draining is None:
            if not relative(self.root, DATABASE).is_file():
                return ServerState()
            with read_only(), database(self.root) as db:
                return self._server(db, target.server)
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO isolated_hosts(server,draining,generation) VALUES (?,?,1)
                ON CONFLICT(server) DO UPDATE SET draining=excluded.draining,
                generation=isolated_hosts.generation+1 WHERE isolated_hosts.draining!=excluded.draining""",
                (target.server, draining),
            )
            return self._server(db, target.server)

    @staticmethod
    def _candidate(db: Connection, run: Run) -> Run:
        if run.predecessor is None:
            return run
        parent = _require_run(db, run.predecessor)
        if parent.finished_at is not None and (
            parent.result is None or not parent.result.accepted_sha
        ):
            outcome = parent.result.outcome if parent.result is not None else "unknown"
            return run.model_copy(
                update={
                    "base": None,
                    "wait_reason": "dependency",
                    "reason": f"Predecessor {parent.id} ended {outcome}. "
                    f"Use runs after {run.id} NEW_ID or runs stop {run.id} REASON.",
                }
            )
        if (
            parent.finished_at is None
            or parent.result is None
            or parent.result.accepted_sha is None
        ):
            return run.model_copy(
                update={
                    "reason": f"Waiting for accepted run {parent.id}",
                    "wait_reason": "dependency",
                }
            )
        return run.model_copy(
            update={"base": Base(commit=parent.result.accepted_sha, branch=run.source_branch)}
        )

    @staticmethod
    def _reserve(
        run: Run,
        limit: Callable[[str], int],
        slots: int,
        server: ServerState,
        host_slots: int,
        reachable: Mapping[ConnectionKey, Reachability],
        probes: dict[ConnectionKey, HostTarget],
    ) -> Run:
        try:
            maximum = limit(run.config_path)
        except (OSError, ValueError) as exc:
            return run.model_copy(update={"reason": str(exc), "wait_reason": "configuration"})
        target = run.target
        reason = slot_reason(maximum, slots, server, host_slots, target.name if target else None)
        if reason is not None:
            return run.model_copy(update={"reason": reason[1], "wait_reason": reason[0]})
        if target is not None:
            response = reachable.get(target.connection)
            if response is None:
                probes.setdefault(target.connection, target)
                if run.wait_reason == "connectivity":
                    return run
                return run.model_copy(
                    update={
                        "reason": "Checking the selected sandbox host",
                        "wait_reason": "connectivity",
                    },
                )
            if response.reason is not None:
                return run.model_copy(
                    update={
                        "reason": response.reason,
                        "admission_blocked": response.manual,
                        "wait_reason": "manual" if response.manual else "connectivity",
                    }
                )
        return run.transition(
            "admitted", reserved=True, admitted_at=time.time(), reason=None, wait_reason=None
        )

    def stop(self, run_id: str, reason: str) -> Run:
        with database(self.root) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            if run.finished_at is not None or run.result or run.stop_reason:
                return run
            now = time.time()
            if not run.reserved:
                stopped = run.transition(
                    "cancelled",
                    result=Result(outcome="cancelled", reason=reason),
                    stop_reason=reason,
                    finished_at=now,
                )
            else:
                stopped = run.model_copy(update={"stop_reason": reason})
            stopped = _wait_checkpoint(run, stopped)
            _store(db, stopped)
            # A granted assignment may already be running. Retire only requests awaiting a grant.
            db.execute(
                """UPDATE worker_requests SET status='released', ready=0, released_at=?
                WHERE run_id=? AND source='isolated' AND status='waiting'""",
                (now, run_id),
            )
            return stopped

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
            if (
                not run.reserved
                or run.stop_reason
                or run.result
                or (run.target is not None and not run.start_confirmed)
            ):
                return False
            return request_worker_slot(
                db, lease.run_id, lease.dispatch, lease.pool, "isolated", limit
            )

    def pause_worker_requests(self, run_id: str) -> None:
        with database(self.root) as db:
            db.execute(
                "UPDATE worker_requests SET ready=0 WHERE run_id=? AND status='waiting'",
                (run_id,),
            )

    def release_workers(self, run_id: str, dispatches: Sequence[str]) -> None:
        if dispatches:
            with database(self.root) as db:
                now = time.time()
                db.executemany(
                    """UPDATE worker_requests SET status='released',released_at=COALESCE(released_at,?)
                    WHERE run_id=? AND dispatch_id=? AND source='isolated'""",
                    ((now, run_id, dispatch_id) for dispatch_id in dispatches),
                )

    def worker_waits(self, run_id: str) -> dict[str, tuple[WaitSpan, ...]]:
        with read_only(), database(self.root) as db:
            return {
                dispatch: (WaitSpan(reason="worker_pool", began_at=started, ended_at=ended),)
                for dispatch, started, ended in db.execute(
                    """SELECT dispatch_id,requested_at,COALESCE(granted_at,released_at)
                    FROM worker_requests WHERE run_id=? ORDER BY seq""",
                    (run_id,),
                )
            }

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
            finished = _wait_checkpoint(run, finished)
            _store(db, finished)
            db.execute(
                """UPDATE worker_requests SET status='released',released_at=COALESCE(released_at,?)
                WHERE run_id=?""",
                (time.time(), run_id),
            )
            return finished


def _wait_checkpoint(before: Run, after: Run) -> Run:
    reason = after.wait_reason if not after.stop_reason and not after.result else None
    if before.wait_reason == reason:
        return after
    now = time.time()
    spans = list(before.waits)
    if spans and spans[-1].ended_at is None:
        spans[-1] = spans[-1].model_copy(update={"ended_at": now})
    if reason is not None:
        began_at = after.question_at if reason == "owner" and after.question_at is not None else now
        spans.append(WaitSpan(reason=reason, began_at=began_at))
    return after.model_copy(update={"wait_reason": reason, "waits": tuple(spans)})
