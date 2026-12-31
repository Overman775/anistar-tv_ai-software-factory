"""SQLite registry for isolated runs in the controlling checkout."""

import json
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED, Connection, Cursor, OperationalError
from typing import BinaryIO, Literal

from factory.contracts.admission import WorkerAdmission, WorkerBinding, WorkerEvidence, WorkerTicket
from factory.contracts.runs import (
    AnswerCommand,
    FactPage,
    FactSource,
    LedgerFact,
    RunAddress,
    RunMaintenance,
    RunUpdate,
    ledger_source_id,
    same_ledger_fact,
)
from factory.database.sqlite import artifacts, graph_documents
from factory.database.sqlite.adapter import (
    ArtifactPlacement,
    artifact_file,
    artifact_placement,
    storage_directory,
)
from factory.database.sqlite.layout import RecoveryReadTimeout
from factory.database.sqlite.workflow_db import (
    database,
    database_path,
    read_only,
    request_worker_slot,
)
from factory.isolated_runs.archive_files import (
    AbsentGit,
    BeforeStartEvidence,
    BeforeStartProof,
    LostProof,
    ReceiptGap,
    ReceiptInput,
    ReceiptOwner,
    ReceiptWaits,
    ResultReceipt,
)
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import (
    TIMEOUT_REASON,
    ApplyIntent,
    Base,
    CollectRequest,
    ExpiryReceipt,
    Mode,
    ObserverReservation,
    OwnerAnswerDelivery,
    Request,
    Result,
    Run,
    TerminalObserveRequest,
    WaitSpan,
)
from factory.isolated_runs.git_archive import require_public_base, verify_accepted_ref
from factory.isolated_runs.hosts import ConnectionKey, HostCapacity, HostTarget, capacities
from factory.isolated_runs.pr_base import infer_pr_base
from factory.isolated_runs.scheduler import Reachability, ServerState, slot_reason
from factory.locations import CopyGrant, ProjectLocations, copy_grant, physical_checkout
from factory.maintenance import reservation
from factory.paths import ISOLATED_RUN_MEMORY
from factory.project.profile_io import bound_project_locations
from factory.runtime.history.artifact_ref import (
    ARTIFACT_PAGE_BYTES,
    ArtifactDeferred,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require

_VIEW_WRITE_WAIT = 0.05
_ANSWER_COMMAND_COLUMNS = (
    "command_id,question_id,dispatch_id,epoch,answer,authorize_failure,state,reason"
)
_LOCAL_RECOVERY_TRANSITIONS = frozenset(
    {("observation", "reconciliation"), ("reconciliation", "observation")}
)


class StaleCheckpoint(Invalid):
    """A reply belongs to an earlier run checkpoint."""


class ViewPreflightTimeout(StaleCheckpoint):
    """Control could not open the store within the current view's write budget."""


def _observation_write_time(remaining: Callable[[], float] | None) -> float | None:
    if remaining is None:
        return None
    seconds = remaining()
    if seconds <= 0:
        raise StaleCheckpoint("Runtime view expired during Control write")
    return seconds


def _commit_view(db: Connection, remaining: Callable[[], float], deadline: float) -> None:
    # A reader can block COMMIT even after BEGIN IMMEDIATE. Retry only that statement
    # in the still-open transaction, before the connection context rolls it back.
    db.execute("PRAGMA busy_timeout=0")
    delay = 0.001
    while True:
        _observation_write_time(remaining)
        try:
            db.execute("COMMIT")
            return
        except OperationalError as exc:
            if (
                exc.sqlite_errorcode != SQLITE_BUSY
                or not db.in_transaction
                or delay >= min(remaining(), deadline - time.monotonic())
            ):
                raise
            time.sleep(delay)
            if time.monotonic() >= deadline:
                raise
            delay *= 2


@dataclass(frozen=True)
class FactCheckpoint:
    source: FactSource
    next_fact: int
    observation_seq: int


@dataclass(frozen=True)
class FactPageCommit:
    next_fact: int
    cursors: tuple[str, ...]
    duplicate: bool


@dataclass(frozen=True)
class ArtifactCheckpoint:
    fact: FactCheckpoint
    placement: ArtifactPlacement
    next_artifact: int
    mode: Mode


def _find(db: Connection, run_id: str) -> Run | None:
    row = db.execute(
        "SELECT record,result_id FROM isolated_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    return _read_run(*row) if row else None


def _read_run(record: str, result_id: str | None) -> Run:
    return Run.model_validate_json(record).model_copy(update={"result_id": result_id})


def _require_run(db: Connection, run_id: str) -> Run:
    run = _find(db, run_id)
    if run is None:
        raise Invalid(f"Unknown isolated run: {run_id}")
    return run


def _public_predecessor(db: Connection, predecessor: str, *, child: str | None = None) -> Run:
    """Return the immediate parent from the same traversal that checks its ancestry."""
    seen = {child}
    parent = current = _require_run(db, predecessor)
    while True:
        require(current.id not in seen, "Dependency would create a cycle")
        require(current.private_input is None, "A private Worktree run cannot be a predecessor")
        if current.predecessor is None:
            return parent
        seen.add(current.id)
        current = _require_run(db, current.predecessor)


def _input_wait(run: Run, kind: Literal["dependency", "configuration"], reason: str) -> Run:
    # A root owns its submitted base. Only a predecessor-derived binding can be discarded.
    return run.model_copy(
        update={
            "base": run.base if run.predecessor is None else None,
            "predecessor_result_id": None,
            "wait_reason": kind,
            "reason": reason,
        }
    )


def _private_bases(db: Connection) -> tuple[str, ...]:
    return tuple(
        row[0]
        for row in db.execute(
            "SELECT json_extract(record, '$.private_input.commit') FROM isolated_runs "
            "WHERE json_extract(record, '$.private_input.commit') IS NOT NULL "
            "UNION SELECT json_extract(d.payload,'$.git.head') FROM isolated_runs i "
            "JOIN graph_documents d ON d.id=i.result_id "
            "WHERE d.kind='result-receipt' AND json_extract(d.payload,'$.git.kind')='recovery'"
        )
    )


def _predecessor_branches(db: Connection, predecessor: str | None) -> Iterator[str | None]:
    while predecessor is not None:
        run = _require_run(db, predecessor)
        yield run.source_branch
        predecessor = run.predecessor


def _project_id(db: Connection) -> str | None:
    row = db.execute("SELECT project_id FROM isolated_project").fetchone()
    return str(row[0]) if row else None


def _matches_worker(run: Run, ticket: WorkerTicket, project_id: str | None) -> bool:
    scope = ticket.scope
    return (
        run.id == scope.address.run_id
        and project_id == scope.address.factory_id
        and (run.pilot_bundle_sha256 is not None or run.intake is not None)
        and (run.mode in {"shared", "worktree"} or run.start_confirmed)
        and (
            run.resource_id == scope.resource_id
            or run.mode == "worktree"
            and run.target is None
            and any(
                grant.checkout.root.path == scope.resource_id
                for grant in run.task_copy_grants.values()
            )
        )
        and run.start_attempt_id == scope.start_attempt_id
    )


def _worker_run(db: Connection, ticket: WorkerTicket) -> Run:
    run = _require_run(db, ticket.scope.address.run_id)
    require(
        _matches_worker(run, ticket, _project_id(db)),
        "Worker ticket belongs to an earlier or different run binding",
    )
    return run


def _worker_slot(db: Connection, run_id: str, dispatch_id: str) -> tuple[str, float | None] | None:
    row = db.execute(
        """SELECT status,released_at FROM worker_requests
        WHERE run_id=? AND dispatch_id=? AND source='isolated'""",
        (run_id, dispatch_id),
    ).fetchone()
    return (row[0], row[1]) if row else None


def _worker_admission(
    db: Connection, run: Run, ticket: WorkerTicket, *, unstarted: bool = False
) -> WorkerAdmission:
    admission = run.worker_admissions.get(ticket.dispatch_id)
    require(
        admission is not None and admission.ticket == ticket, "Unknown or changed worker ticket"
    )
    assert admission is not None
    slot = _worker_slot(db, run.id, ticket.dispatch_id)
    status = slot[0] if slot else None
    require(
        status == "granted"
        or unstarted
        and status in {"waiting", "released"}
        or status == "released"
        and admission.evidence is not None
        and admission.evidence.status in {"effects_stopped", "not_created"},
        "Worker reservation has not been granted",
    )
    return admission


def _store_worker(db: Connection, run: Run, admission: WorkerAdmission) -> None:
    _store(
        db,
        run.model_copy(
            update={
                "worker_admissions": {
                    **run.worker_admissions,
                    admission.ticket.dispatch_id: admission,
                }
            }
        ),
    )


def _open(db: Connection, *, reserved_only: bool = False) -> list[Run]:
    query = "SELECT record,result_id FROM isolated_runs WHERE finished_at IS NULL"
    if reserved_only:
        query += " AND reserved=1"
    return [_read_run(*row) for row in db.execute(query + " ORDER BY seq")]


def _pending_publication(db: Connection) -> list[Run]:
    return [
        _read_run(record, result_id)
        for record, result_id in db.execute(
            """SELECT record,result_id FROM isolated_runs
            WHERE finished_at IS NOT NULL AND result_id IS NOT NULL
            AND json_extract(record, '$.result.outcome') = 'completed'
            AND json_type(record, '$.request.delivery') = 'object'
            AND json_extract(record, '$.delivery_error') IS NULL
            AND json_extract(record, '$.requested_delivery_done') = 0
            ORDER BY seq"""
        )
    ]


def _shared_checkout_busy(db: Connection) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM runs WHERE current=1
        UNION ALL SELECT 1 FROM isolated_runs
        WHERE reserved=1 AND json_extract(record, '$.mode')='shared' LIMIT 1"""
        ).fetchone()
        is not None
    )


def _store(db: Connection, run: Run) -> None:
    record = Run.model_validate_json(run.model_dump_json())
    before = _require_run(db, run.id)
    require(
        (record.profile_id, record.collection) == (before.profile_id, before.collection),
        "Original run collection and profile changed",
    )
    # Ordinary scheduling and command writes cannot clear the private reader reservation.
    record = record.model_copy(
        update={
            "observer_pending": before.observer_pending,
            "owner_answer_delivery": before.owner_answer_delivery,
            "result_id": before.result_id,
            "terminal_input_id": before.terminal_input_id,
        }
    )
    db.execute(
        "UPDATE isolated_runs SET record=? WHERE run_id=?", (record.model_dump_json(), run.id)
    )
    if run.pending_expiry is not None:
        _pause_worker_requests(db, run.id)
    _publish_fact(
        db,
        run.id,
        RunUpdate(source_id="control:" + uuid.uuid4().hex, kind="checkpoint", data=record.public()),
    )


def _pause_worker_requests(db: Connection, run_id: str) -> None:
    db.execute(
        "UPDATE worker_requests SET ready=0 WHERE run_id=? AND status='waiting'",
        (run_id,),
    )


def _retire_worker_requests(db: Connection, run_id: str, now: float) -> None:
    # A granted assignment may already be running. Retire only requests awaiting a grant.
    db.execute(
        """UPDATE worker_requests SET status='released', ready=0, released_at=?
        WHERE run_id=? AND source='isolated' AND status='waiting'""",
        (now, run_id),
    )


def _require_workers_retired(db: Connection, run: Run) -> None:
    granted = db.execute(
        "SELECT dispatch_id FROM worker_requests WHERE run_id=? AND status='granted'", (run.id,)
    )
    require(
        not any(dispatch in run.worker_admissions for (dispatch,) in granted),
        "Worktree worker reservations await verified reconciliation",
    )


def _publish_fact(
    db: Connection,
    run_id: str,
    update: RunUpdate,
    *,
    replay: Literal["allow", "require", "forbid"] = "allow",
) -> str:
    row = db.execute(
        "SELECT cursor,payload FROM run_observations WHERE run_id=? AND source_id=?",
        (run_id, update.source_id),
    ).fetchone()
    if row is not None:
        require(replay != "forbid", "Ledger fact already exists beyond the committed position")
        stored = RunUpdate.model_validate_json(row[1])
        matches = (
            same_ledger_fact(stored, update)
            if update.source_id.startswith("ledger:")
            else stored == update
        )
        require(
            matches,
            "Source fact already has different content",
        )
        return str(row[0])
    require(replay != "require", "Committed Ledger fact is missing")
    cursor = uuid.uuid4().hex
    db.execute(
        "INSERT INTO run_observations(run_id,source_id,cursor,payload) VALUES (?,?,?,?)",
        (run_id, update.source_id, cursor, update.model_dump_json()),
    )
    return cursor


def _fact_checkpoint(
    db: Connection, source: FactSource, *, deferred_start: bool = False
) -> tuple[FactCheckpoint, Run]:
    run_id = source.address.run_id
    row = db.execute(
        """SELECT record,next_fact,
            COALESCE((SELECT max(seq) FROM run_observations WHERE run_id=?), 0),
            (SELECT project_id FROM isolated_project)
        FROM isolated_runs WHERE run_id=?""",
        (run_id, run_id),
    ).fetchone()
    require(row is not None, "Unknown isolated run")
    assert row is not None
    record, next_fact, observation_seq, factory_id = row
    run = Run.model_validate_json(record)
    _require_fact_source(run, source, factory_id, deferred_start=deferred_start)
    return FactCheckpoint(source, next_fact, observation_seq), run


def _require_fact_source(
    run: Run, source: FactSource, factory_id: str | None, *, deferred_start: bool
) -> None:
    detached = run.detached_approval
    generation = detached.runtime_sha256 if detached else run.private_generation
    confirmed_start = (
        run.target is not None
        or run.mode == "container"
        and (run.intake is not None or run.pilot_bundle_sha256 is not None)
    )
    require(
        source.address.factory_id == factory_id
        and source.resource_id == run.resource_id
        and source.start_attempt_id == run.start_attempt_id
        and (generation is None or source.generation == generation)
        and (deferred_start or not confirmed_start or run.start_confirmed)
        and run.reserved
        and run.prepared_at is not None
        and run.finished_at is None
        and not run.lost_resource,
        "Ledger receipt belongs to another or unconfirmed Control binding",
    )


def _compare_fact_checkpoint(db: Connection, expected: FactCheckpoint, source: FactSource) -> Run:
    require(expected.source == source, "Ledger receipt belongs to another Runtime binding")
    try:
        current, run = _fact_checkpoint(db, source)
    except Invalid:
        raise StaleCheckpoint("Control binding changed while receiving Ledger facts") from None
    if current != expected:
        raise StaleCheckpoint("Control checkpoint changed while receiving Ledger facts")
    return run


def _commit_ledger_fact(
    db: Connection, run_id: str, index: int, fact: LedgerFact, *, compare: bool
) -> str:
    require(fact.source_id == ledger_source_id(run_id, index), "Invalid Ledger fact source index")
    return _publish_fact(db, run_id, fact, replay="require" if compare else "forbid")


def _advance_fact(db: Connection, run_id: str, start: int, end: int) -> None:
    if end != start:
        changed = db.execute(
            "UPDATE isolated_runs SET next_fact=? WHERE run_id=? AND next_fact=?",
            (end, run_id, start),
        ).rowcount
        require(changed == 1, "Control Ledger position changed")


def append_final_facts(
    db: Connection, expected: FactCheckpoint, source: FactSource, facts: Iterable[LedgerFact]
) -> int:
    """Compare the entire sealed prefix and append its tail in I's transaction."""
    require(db.in_transaction, "Final Ledger verification requires the enclosing write transaction")
    _compare_fact_checkpoint(db, expected, source)
    run_id = source.address.run_id
    committed = _committed_ledger(db, run_id)
    end = 0
    for index, fact in enumerate(facts):
        validated = LedgerFact.model_validate(fact.model_dump())
        if index < expected.next_fact:
            _verify_committed_fact(committed.fetchone(), validated)
        else:
            require(committed.fetchone() is None, "Unexpected Ledger fact beyond its position")
            _commit_ledger_fact(db, run_id, index, validated, compare=False)
        end = index + 1
    require(end >= expected.next_fact, "Sealed Ledger is shorter than the committed prefix")
    require(committed.fetchone() is None, "Unexpected Ledger fact beyond its position")
    _advance_fact(db, run_id, expected.next_fact, end)
    return end


def _committed_ledger(db: Connection, run: str) -> Cursor:
    return db.execute(
        """SELECT source_id,payload FROM run_observations
           WHERE run_id=? AND source_id LIKE 'ledger:%' ORDER BY seq""",
        (run,),
    )


def _verify_committed_fact(row: tuple[str, str] | None, expected: LedgerFact) -> None:
    require(
        row is not None
        and row[0] == expected.source_id
        and same_ledger_fact(RunUpdate.model_validate_json(row[1]), expected),
        "Committed Ledger fact has different content",
    )


def verify_accepted_facts(db: Connection, run: str, facts: Iterable[LedgerFact]) -> None:
    committed = _committed_ledger(db, run)
    position = 0
    for position, fact in enumerate(facts, 1):
        require(
            fact.source_id == ledger_source_id(run, position - 1), "Invalid accepted Ledger index"
        )
        _verify_committed_fact(committed.fetchone(), fact)
    require(
        committed.fetchone() is None
        and db.execute("SELECT next_fact FROM isolated_runs WHERE run_id=?", (run,)).fetchone()
        == (position,),
        "Accepted Ledger position differs from its sealed facts",
    )


def _receipt_authority(db: Connection, run: Run) -> tuple[ReceiptOwner, ReceiptInput]:
    row = db.execute(
        """SELECT p.project_id,i.request_key FROM isolated_runs i CROSS JOIN isolated_project p
           WHERE i.run_id=? AND p.singleton=1""",
        (run.id,),
    ).fetchone()
    require(
        row is not None and row[1] == run.request.key and run.profile_id is not None,
        "Result lacks its original project or request",
    )
    assert row is not None and run.profile_id is not None
    return (
        ReceiptOwner(controller_id=row[0], project_id=run.profile_id, run_id=run.id),
        ReceiptInput(
            request_key_digest=digest(run.request.key.encode()),
            definition_sha256=run.definition_sha256,
            accepted_input_identity=graph_identity(
                [
                    run.config_path,
                    run.source_branch,
                    run.original_head,
                    run.mode,
                    run.predecessor,
                    run.base.model_dump(mode="json") if run.base else None,
                    run.request.task,
                    run.request.snapshot,
                    [run.intake.proposal_id, run.intake.graph_sha256, run.intake.policy_sha256]
                    if run.intake
                    else None,
                    run.private_generation,
                    run.detached_approval.runtime_sha256 if run.detached_approval else None,
                    run.result_generation,
                    run.start_attempt_id,
                    run.collection.model_dump(mode="json") if run.collection else None,
                ]
            ),
        ),
    )


def _bind_result(db: Connection, run: Run, receipt: ResultReceipt) -> Run:
    receipt = ResultReceipt.model_validate_json(receipt.model_dump_json())
    owner, accepted = _receipt_authority(db, run)
    require(
        (receipt.owner, receipt.input, receipt.result) == (owner, accepted, run.result),
        "Result receipt differs from its controlling authority",
    )
    key = graph_documents.write(db, "result-receipt", receipt.model_dump(mode="json"))
    require(
        key == receipt.result_id
        and db.execute(
            "UPDATE isolated_runs SET result_id=? WHERE run_id=? AND result_id IS NULL",
            (key, run.id),
        ).rowcount
        == 1,
        "Result was already accepted with another receipt",
    )
    return run.model_copy(update={"result_id": key})


def _check_replay_authority(db: Connection, recorded: Run, observed: Run) -> None:
    expected = observed.model_copy(update={"result_generation": recorded.result_generation})
    require(
        recorded.request == observed.request
        and recorded.resource_id == observed.resource_id
        and recorded.target == observed.target
        and _receipt_authority(db, recorded) == _receipt_authority(db, expected),
        "Result replay belongs to another request or Runtime attempt",
    )


def _require_before_start(db: Connection, run: Run) -> None:
    require(
        run.journal is None
        and not run.start_confirmed
        and run.started_at is None
        and (not run.start_requested or run.stop_applied)
        and run.observer_pending is None
        and not run.worker_admissions
        and db.execute("SELECT next_fact FROM isolated_runs WHERE run_id=?", (run.id,)).fetchone()
        == (0,)
        and artifacts.incoming_head(db, run.id) == 0
        and db.execute(
            """SELECT 1 FROM run_observations WHERE run_id=? AND source_id LIKE 'ledger:%'
               UNION ALL SELECT 1 FROM worker_requests WHERE run_id=? AND status='granted'
               UNION ALL SELECT 1 FROM runs WHERE run_id=? LIMIT 1""",
            (run.id, run.id, run.id),
        ).fetchone()
        is None,
        "Before-start result has existing Runtime facts, artifacts, or writer authority",
    )


def _loss_proof(db: Connection, run: Run) -> LostProof:
    require(run.lost_resource and run.result is not None, "Runtime loss is unproved")
    assert run.result is not None and run.result.reason is not None
    (next_fact,) = db.execute(
        "SELECT next_fact FROM isolated_runs WHERE run_id=?", (run.id,)
    ).fetchone()
    entries = artifacts.verified_incoming(db, run.id)
    return LostProof(
        reason=run.result.reason,
        fact_position=next_fact,
        artifact_position=len(entries),
        private_inventory_digest=graph_identity(
            [[entry.ordinal, *entry.descriptor.logical()] for entry in entries]
        ),
    )


def _before_start_receipt(db: Connection, run: Run) -> ResultReceipt:
    owner, accepted = _receipt_authority(db, run)
    require(run.result is not None, "A before-start receipt requires its outcome")
    assert run.result is not None
    reason = "Workflow was not started"
    return ResultReceipt(
        owner=owner,
        input=accepted,
        result=run.result,
        evidence=BeforeStartEvidence(
            proof=BeforeStartProof(
                authority_id=graph_identity(
                    [
                        owner.model_dump(mode="json"),
                        accepted.model_dump(mode="json"),
                        "before-start",
                    ]
                ),
            )
        ),
        git=AbsentGit(reason=reason),
        waits=ReceiptWaits(run_intervals=run.waits, worker_intervals_by_dispatch={}),
        missing=(ReceiptGap(kind="journal", reason=reason),),
    )


def read_worker_waits(db: Connection, run_id: str) -> dict[str, tuple[WaitSpan, ...]]:
    return {
        dispatch: (WaitSpan(reason="worker_pool", began_at=started, ended_at=ended),)
        for dispatch, started, ended in db.execute(
            """SELECT dispatch_id,requested_at,COALESCE(granted_at,released_at)
            FROM worker_requests WHERE run_id=? ORDER BY seq""",
            (run_id,),
        )
    }


class Registry:
    def __init__(self, root: Path):
        self.root = root
        self._observer_write: ContextVar[
            tuple[
                ObserverReservation,
                Callable[[], AbstractContextManager[None]],
                Callable[[], float] | None,
            ]
            | None
        ] = ContextVar("observer_write", default=None)

    @contextmanager
    def observer_writes(
        self,
        permit: ObserverReservation,
        fence: Callable[[], AbstractContextManager[None]],
        *,
        remaining: Callable[[], float] | None = None,
    ) -> Iterator[None]:
        token = self._observer_write.set((permit, fence, remaining))
        try:
            yield
        finally:
            self._observer_write.reset(token)

    def publish_fact(self, run_id: str, update: RunUpdate) -> str:
        require(
            update.kind != "checkpoint"
            and not update.source_id.startswith(("ledger:", "control:")),
            "Reserved observation source or kind",
        )
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            _require_run(db, run_id)
            return _publish_fact(db, run_id, update)

    @contextmanager
    def _timed_database(
        self, remaining: Callable[[], float] | None, *, initialize: bool = True
    ) -> Iterator[Connection]:
        wait = _observation_write_time(remaining)
        connection = (
            database(self.root, control=True, initialize=initialize)
            if wait is None
            else database(
                self.root, control=True, timeout=min(wait, _VIEW_WRITE_WAIT), initialize=initialize
            )
        )
        opened = False
        try:
            with connection as db:
                opened = True
                yield db
        except Invalid as exc:
            if remaining is None:
                raise
            if not opened and isinstance(exc.__cause__, RecoveryReadTimeout):
                raise ViewPreflightTimeout(
                    "Control store preflight timed out for this Runtime view"
                ) from None
            if getattr(exc.__cause__, "sqlite_errorcode", None) in {SQLITE_BUSY, SQLITE_LOCKED}:
                raise StaleCheckpoint("Control store was busy for this Runtime view") from None
            raise

    @contextmanager
    def _write(
        self, *, reserve: bool = True, placement: ArtifactPlacement | None = None
    ) -> Iterator[Connection]:
        observer = self._observer_write.get()
        fence = nullcontext() if observer is None else observer[1]()
        remaining = observer[2] if observer is not None else None
        ownership = reservation(self.root) if reserve else nullcontext()
        with fence, ownership:
            if placement is not None:
                placement.check_owner()
                if artifact_file(database_path(self.root, control=True)) != placement.control:
                    raise StaleCheckpoint("Artifact Control store changed during collection")
            deadline = time.monotonic() + _VIEW_WRITE_WAIT
            with self._timed_database(remaining, initialize=placement is None) as db:
                db.execute("BEGIN IMMEDIATE")
                _observation_write_time(remaining)
                if observer is not None:
                    self._require_observer_active(db, observer[0])
                yield db
                if remaining is not None:
                    _commit_view(db, remaining, deadline)

    def reserve_observer(
        self, source: FactSource, reservation: ObserverReservation | None = None
    ) -> tuple[ObserverReservation, int]:
        """Persist submission authority and read the committed cursor before any transport call."""
        with self._write() as db:
            checkpoint, run = _fact_checkpoint(db, source, deferred_start=True)
            if (
                run.observer_pending is not None
                or run.stop_reason
                or run.result is not None
                or run.operation not in {"startup", "observation", "owner", "reconciliation"}
            ):
                raise StaleCheckpoint("Another observer is reserved or the run is closing")
            if reservation is None:
                reservation = ObserverReservation(
                    source=source,
                    nonce=uuid.uuid4().hex,
                    no_transfer_authorized=run.target is not None or run.mode == "container",
                )
            else:
                require(
                    reservation.source == source
                    and reservation.local_file is not None
                    and run.target is None
                    and run.mode in {"shared", "worktree"},
                    "Observation proof does not belong to this Local source",
                )
            self._write_private(db, run, observer_pending=reservation)
            return reservation, checkpoint.next_fact

    def record_observer_execution(
        self,
        reservation: ObserverReservation,
        execution_id: str,
        *,
        docker_command_sha256: str | None = None,
    ) -> ObserverReservation:
        with self._write() as db:
            run, pending = self._current_observer(db, reservation)
            require(pending.local_file is None, "Local observation already has its lifetime proof")
            if pending != reservation or (
                pending.execution_id is not None
                and (pending.execution_id, pending.docker_command_sha256)
                != (execution_id, docker_command_sha256)
            ):
                raise StaleCheckpoint("Observation execution proof changed")
            if docker_command_sha256 is not None:
                require(
                    run.target is None
                    and run.mode == "container"
                    and pending.no_transfer_authorized,
                    "Docker execution proof requires a reader without transfer authority",
                )
                _fact_checkpoint(db, reservation.source, deferred_start=True)
            known = ObserverReservation.model_validate(
                {
                    **pending.model_dump(),
                    "execution_id": execution_id,
                    "docker_command_sha256": docker_command_sha256,
                }
            )
            self._write_private(db, run, observer_pending=known)
            return known

    def authorize_observer_transfer(self, reservation: ObserverReservation) -> ObserverReservation:
        """Remove the affirmative no-transfer proof before dispatching independent collection."""
        with self._write() as db:
            run, pending = self._current_observer(db, reservation)
            if (
                pending != reservation
                or not pending.no_transfer_authorized
                or run.target is None
                and run.mode != "container"
            ):
                raise StaleCheckpoint("Observation transfer authority changed")
            self._require_observer_active(db, reservation)
            authorized = pending.model_copy(update={"no_transfer_authorized": False})
            self._write_private(db, run, observer_pending=authorized)
            return authorized

    def clear_observer(self, reservation: ObserverReservation) -> None:
        """The caller owns conclusive non-submission or retirement of this exact execution."""
        with self._write() as db:
            run, pending = self._current_observer(db, reservation)
            if pending != reservation:
                raise StaleCheckpoint("Observation reservation changed before retirement")
            self._write_private(db, run, observer_pending=None)

    def clear_inherited_local_observer(self, reservation: ObserverReservation) -> None:
        """The Host must hold the re-acquired lifetime lock during this exact CAS."""
        with self._write() as db:
            run, pending = self._current_observer(db, reservation)
            if (
                pending != reservation
                or pending.local_file is None
                or run.target is not None
                or run.mode not in {"shared", "worktree"}
            ):
                raise StaleCheckpoint("Local observation proof changed")
            self._write_private(db, run, observer_pending=None)

    def reserve_terminal_collect(
        self, request: CollectRequest | TerminalObserveRequest
    ) -> ObserverReservation:
        phase: Literal["observe", "produce"] = (
            "observe" if isinstance(request, TerminalObserveRequest) else "produce"
        )
        expected = self.artifact_checkpoint(request.source)
        with self._artifact_write(expected) as (db, run, facts):
            require(
                facts == expected.fact
                and run.operation == "archive"
                and run.observer_pending is None
                and run.result is not None
                and run.result.identity == request.result_identity
                and run.profile_id == request.profile_id
                and run.collection == request.collection,
                "Terminal collect has no vacant permit for this bound result",
            )
            require(
                not expected.placement.same_file,
                "Same-file closure has no transport permit",
            )
            permit = ObserverReservation(
                source=request.source,
                nonce=request.request_id,
                purpose="terminal_collect",
                request_identity=request.identity,
                phase=phase,
            )
            self._write_private(db, run, observer_pending=permit)
            return permit

    @staticmethod
    def _current_terminal_collect(db: Connection, permit: ObserverReservation) -> Run:
        run = _require_run(db, permit.source.address.run_id)
        if permit.purpose != "terminal_collect" or run.observer_pending != permit:
            raise StaleCheckpoint("Terminal collect execution or permit changed")
        return run

    def record_terminal_collect_execution(
        self, permit: ObserverReservation, execution_id: str
    ) -> ObserverReservation:
        with self._write() as db:
            run = self._current_terminal_collect(db, permit)
            require(permit.execution_id is None, "Terminal collect execution was already recorded")
            known = ObserverReservation.model_validate(
                {**permit.model_dump(), "execution_id": execution_id}
            )
            self._write_private(db, run, observer_pending=known)
            return known

    def reserve_terminal_stat(self, permit: ObserverReservation) -> ObserverReservation:
        """The caller has proved retirement of the output-producing command."""
        with self._write() as db:
            run = self._current_terminal_collect(db, permit)
            require(
                permit.phase == "produce" and permit.execution_id is not None,
                "Terminal collect producer execution is unproved",
            )
            pending = permit.model_copy(update={"phase": "stat", "execution_id": None})
            self._write_private(db, run, observer_pending=pending)
            return pending

    def clear_terminal_collect(self, permit: ObserverReservation) -> None:
        """The owner proved non-submission or retirement and closed all output handles."""
        with self._write() as db:
            run = self._current_terminal_collect(db, permit)
            self._write_private(db, run, observer_pending=None)

    def clear_inherited_sandbox_command(self, observed: Run, permit: ObserverReservation) -> None:
        """The Host holds its lock and has verified exit of this exact single command."""
        with self._write() as db:
            current = _require_run(db, permit.source.address.run_id)
            self._check_response(current, observed)
            if (
                current.observer_pending != permit
                or current.detached_approval != observed.detached_approval
                or current.private_generation != observed.private_generation
                or (current.image, current.image_id, current.platform)
                != (observed.image, observed.image_id, observed.platform)
            ):
                raise StaleCheckpoint("Inherited OpenSandbox command or binding changed")
            require(
                current.target is not None
                and permit.known_single_sandbox_command
                and (permit.purpose == "observe" or current.operation == "archive"),
                "OpenSandbox command is missing its exact retirement authority",
            )
            if permit.purpose == "observe":
                _fact_checkpoint(db, permit.source, deferred_start=True)
            self._write_private(db, current, observer_pending=None)

    def clear_inherited_docker_observer(self, observed: Run, permit: ObserverReservation) -> None:
        """The Host holds its lock and verified retirement of this exact foreground exec."""
        with self._write() as db:
            current = _require_run(db, permit.source.address.run_id)
            self._check_response(current, observed)
            if (
                current.observer_pending != permit
                or observed.observer_pending != permit
                or current.docker_approval != observed.docker_approval
                or (current.image, current.image_id, current.platform)
                != (observed.image, observed.image_id, observed.platform)
            ):
                raise StaleCheckpoint("Inherited Docker observation or binding changed")
            require(
                current.target is None
                and current.mode == observed.mode == "container"
                and permit.purpose == "observe"
                and permit.known_single_docker_observer,
                "Docker observation is missing its exact retirement authority",
            )
            _fact_checkpoint(db, permit.source, deferred_start=True)
            self._write_private(db, current, observer_pending=None)

    def resource_release_inputs(self, observed: Run) -> tuple[str, ...]:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            _, dependents = self._release_inputs(db, observed, operation="cleanup")
            return dependents

    def terminal_input_release_inputs(self, observed: Run) -> tuple[str, ...]:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            _, dependents = self._release_inputs(db, observed, operation="record-outcome")
            return dependents

    def _release_inputs(
        self, db: Connection, observed: Run, *, operation: Literal["cleanup", "record-outcome"]
    ) -> tuple[Run, tuple[str, ...]]:
        current = _require_run(db, observed.id)
        self._check_response(current, observed)
        require(
            current.reserved
            and current.operation == operation
            and not current.lost_resource
            and current.result_id is not None
            and current.result_id == observed.result_id
            and current.result_generation == observed.result_generation
            and current.terminal_input_id == observed.terminal_input_id
            and current.delete_acknowledged == observed.delete_acknowledged
            and (
                current.resource_id is not None
                if operation == "cleanup"
                else current.terminal_input_id is not None
            ),
            "Resource release owner or accepted receipt changed",
        )
        require(current.observer_pending is None, "Observation retirement is unproved")
        _require_workers_retired(db, current)
        require(current.create_intent is None, "Resource creation outcome is unresolved")
        require(
            current.question is None
            and current.pending_expiry is None
            and (current.owner_answer_delivery is None or current.owner_answer_delivery.confirmed),
            "An owner reply or expiry is unresolved",
        )
        require(
            db.execute(
                """SELECT 1 FROM run_answer_commands
                   WHERE run_id=? AND state IN ('recorded','unknown') LIMIT 1""",
                (current.id,),
            ).fetchone()
            is None,
            "A worker answer is unresolved",
        )
        require(
            (current.owner_apply is None or current.owner_apply.confirmed)
            and all(
                key in current.deliveries or not (intent.push_started or intent.effect_started)
                for key, intent in current.delivery_intents.items()
            ),
            "An apply or delivery effect is unresolved",
        )
        dependents = []
        for child_id, reserved, resource in db.execute(
            """SELECT run_id,reserved,json_extract(record,'$.resource_id') FROM isolated_runs
               WHERE finished_at IS NULL AND json_extract(record,'$.predecessor')=? ORDER BY seq""",
            (current.id,),
        ):
            # A queued child uses accepted project custody. It cannot use the producer's
            # resource and still needs its own verification before admission.
            require(not reserved and resource is None, "A dependent run already owns a resource")
            dependents.append(str(child_id))
        return current, tuple(dependents)

    def begin_resource_deletion(self, observed: Run, dependents: tuple[str, ...]) -> Run:
        with self._write() as db:
            current, latest = self._release_inputs(db, observed, operation="cleanup")
            if latest != dependents or current.delete_requested:
                raise StaleCheckpoint("Resource release intent or dependents changed")
            updated = current.model_copy(
                update={
                    "cleanup_requested": True,
                    "delete_requested": True,
                    "reason": "Resource deletion outcome needs reconciliation",
                }
            )
            _store(db, updated)
            return updated

    def acknowledge_resource_deletion(self, observed: Run) -> Run:
        def acknowledge(current: Run) -> Run:
            require(
                current.result_id is not None
                and current.result_id == observed.result_id
                and current.delete_requested,
                "Resource deletion acknowledgement has no matching intent",
            )
            return current.model_copy(
                update={
                    "delete_acknowledged": True,
                    "reason": "Waiting for confirmed resource removal",
                }
            )

        return self.apply(observed, acknowledge)

    def confirm_resource_absence(self, observed: Run, dependents: tuple[str, ...]) -> None:
        with self._write() as db:
            current, latest = self._release_inputs(db, observed, operation="cleanup")
            if latest != dependents:
                raise StaleCheckpoint("Dependent run set changed before resource release")
            updated = current.transition(
                "removed", cleanup_requested=True, reason=None, wait_reason=None
            )
            _store(db, _wait_checkpoint(current, updated))

    @staticmethod
    def _current_observer(
        db: Connection, reservation: ObserverReservation
    ) -> tuple[Run, ObserverReservation]:
        run = _require_run(db, reservation.source.address.run_id)
        pending = run.observer_pending
        if (
            reservation.purpose != "observe"
            or pending is None
            or pending.purpose != "observe"
            or (pending.source, pending.nonce) != (reservation.source, reservation.nonce)
            or pending.local_file != reservation.local_file
            or reservation.execution_id is not None
            and pending.execution_id != reservation.execution_id
        ):
            raise StaleCheckpoint("Observation reservation changed")
        return run, pending

    @staticmethod
    def _write_private(db: Connection, run: Run, **changes: object) -> None:
        updated = run.model_copy(update=changes)
        db.execute(
            "UPDATE isolated_runs SET record=? WHERE run_id=?", (updated.model_dump_json(), run.id)
        )

    def check_observer_view(self, reservation: ObserverReservation) -> None:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            self._require_observer_active(db, reservation)

    def _require_observer_active(self, db: Connection, reservation: ObserverReservation) -> None:
        run, _ = self._current_observer(db, reservation)
        _require_fact_source(run, reservation.source, _project_id(db), deferred_start=True)
        if (
            run.stop_reason
            or run.result is not None
            or run.operation not in {"startup", "observation", "owner", "reconciliation"}
        ):
            raise StaleCheckpoint("Observation no longer belongs to an active run")

    def fact_checkpoint(self, source: FactSource) -> FactCheckpoint:
        """Read the expected position using a source constructed by the Control owner."""
        with read_only(), database(self.root, control=True) as db:
            return _fact_checkpoint(db, source)[0]

    def apply_fact_page(
        self,
        expected: FactCheckpoint,
        source: FactSource,
        page: FactPage,
        *,
        session: AbstractContextManager[None],
        observer: ObserverReservation | None = None,
    ) -> FactPageCommit:
        """Hold the Control owner's current-session guard through commit."""
        page = FactPage.model_validate(page.model_dump())
        run_id = source.address.run_id
        with session, self._write() as db:
            if observer is not None:
                require(
                    observer.source == source, "Observation reservation belongs to another Runtime"
                )
                self._current_observer(db, observer)
            run = _compare_fact_checkpoint(db, expected, source)
            require(
                not run.stop_reason and run.result is None,
                "Live Ledger receipt belongs to a stopped or terminal Control run",
            )
            next_fact = expected.next_fact
            require(page.head >= next_fact, "Ledger head regressed below the committed position")
            duplicate = page.start < next_fact and page.end <= next_fact
            require(duplicate or page.start == next_fact, "Ledger fact gap or overlapping page")
            cursors = tuple(
                _commit_ledger_fact(db, run_id, index, fact, compare=duplicate)
                for index, fact in enumerate(page.facts, start=page.start)
            )
            if not duplicate:
                _advance_fact(db, run_id, next_fact, page.end)
                next_fact = page.end
            return FactPageCommit(next_fact, cursors, duplicate)

    def artifact_checkpoint(self, source: FactSource) -> ArtifactCheckpoint:
        """Authorize the checkout first. Never hold a SQLite snapshot across Git."""
        control = artifact_file(database_path(self.root, control=True))
        with read_only(), database(self.root, control=True) as db:
            _, owner = _fact_checkpoint(db, source)
        workspace = Path(source.resource_id) if owner.mode != "container" else None
        placement = artifact_placement(self.root, owner.id, workspace)
        require(placement.control == control, "Artifact Control store changed")
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            facts, run = _fact_checkpoint(db, source)
            require(run.mode == owner.mode, "Artifact resource mode changed")
            if not placement.matches(self.root, run.id, workspace):
                raise StaleCheckpoint("Artifact storage changed during collection")
            position = artifacts.incoming_head(db, run.id)
            require(
                not placement.same_file or position == 0,
                "Same-file artifact owner has incoming links",
            )
            return ArtifactCheckpoint(facts, placement, position, run.mode)

    @contextmanager
    def _artifact_write(
        self, expected: ArtifactCheckpoint
    ) -> Iterator[tuple[Connection, Run, FactCheckpoint]]:
        """Fence both a live page and a terminal permit with the original storage proof."""
        source = expected.fact.source
        workspace = Path(source.resource_id) if expected.mode != "container" else None
        with self._write(placement=expected.placement) as db:
            try:
                facts, run = _fact_checkpoint(db, source)
            except Invalid:
                raise StaleCheckpoint("Control binding changed while receiving artifacts") from None
            # Live facts advance independently of the file cursor.
            if (
                run.mode != expected.mode
                or artifacts.incoming_head(db, run.id) != expected.next_artifact
                or not expected.placement.matches(self.root, run.id, workspace)
            ):
                raise StaleCheckpoint("Artifact storage or position changed during collection")
            yield db, run, facts
            if not expected.placement.matches(self.root, run.id, workspace):
                raise StaleCheckpoint("Artifact storage changed during collection")

    def closed_checkpoint(
        self, source: FactSource, placement: ArtifactPlacement
    ) -> ArtifactCheckpoint:
        """Use the original verified placement without resolving the receiver again."""
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            facts, run = _fact_checkpoint(db, source)
            return self._closed_checkpoint(db, facts, run, placement)

    def _closed_checkpoint(
        self, db: Connection, facts: FactCheckpoint, run: Run, placement: ArtifactPlacement
    ) -> ArtifactCheckpoint:
        require(
            artifact_file(database_path(self.root, control=True)) == placement.control,
            "Terminal Control store changed",
        )
        require(
            run.operation == "archive" and run.observer_pending is None,
            "Terminal Control stage or observation retirement changed",
        )
        position = artifacts.incoming_head(db, run.id)
        require(not placement.same_file or position == 0, "Same-file source has incoming links")
        return ArtifactCheckpoint(facts, placement, position, run.mode)

    def apply_artifact_page(
        self,
        expected: ArtifactCheckpoint,
        source: FactSource,
        window: ArtifactRange,
        reply: ArtifactPage | ArtifactDeferred,
        stream: BinaryIO | None,
        *,
        session: AbstractContextManager[None],
    ) -> int:
        """Commit one private range under the same owner session fence as Ledger facts."""
        require(
            source == expected.fact.source
            and reply.run_id == source.address.run_id
            and reply.window == window,
            "Artifact reply belongs to another Runtime binding or request",
        )
        reply.validate()
        require(window.byte_limit <= ARTIFACT_PAGE_BYTES, "Live artifact byte budget exceeded")
        needs_bytes = isinstance(reply, ArtifactPage) and not expected.placement.same_file
        require((stream is not None) == needs_bytes, "Invalid body stream for artifact reply")
        if stream is not None:
            assert isinstance(reply, ArtifactPage)
            artifacts.verify_stream(reply.entries, stream)
        with session, self._artifact_write(expected) as (db, run, _):
            require(
                not run.stop_reason and run.result is None,
                "Live artifact receipt belongs to a stopped or terminal Control run",
            )
            if expected.placement.same_file:
                artifacts.verify_original_page(db, reply)
                return expected.next_artifact
            if isinstance(reply, ArtifactDeferred):
                require(
                    reply.window.start == expected.next_artifact,
                    "Deferred artifact is outside the committed position",
                )
                return expected.next_artifact
            assert stream is not None
            return artifacts.stage_page(db, reply, stream)

    def accept_result(
        self,
        observed: Run,
        receipt: ResultReceipt,
        outcome: str,
        *,
        control_file: tuple[int, int],
        expected: ArtifactCheckpoint | None = None,
        facts: Iterable[LedgerFact] = (),
        write_journal: Callable[[Connection, Run], None] | None = None,
        diagnostic: dict[str, object] | None = None,
        terminal_input_id: str | None = None,
    ) -> str:
        """Commit the verified journal, receipt, eligibility and stage on one owner connection."""
        with self._write() as db:
            require(
                artifact_file(database_path(self.root, control=True)) == control_file,
                "Terminal Control store changed",
            )
            current = _require_run(db, observed.id)
            _check_replay_authority(db, current, observed)
            if current.result_id is None and expected is not None:
                current = current.model_copy(
                    update={"result_generation": expected.fact.source.generation}
                )
            owner, accepted = _receipt_authority(db, current)
            require(
                (receipt.owner, receipt.input, receipt.result) == (owner, accepted, current.result),
                "Result receipt differs from its controlling authority",
            )
            require(current.observer_pending is None, "Observation retirement is unproved")
            if current.result_id is not None:
                require(
                    current.result_id == receipt.result_id
                    and graph_documents.read(db, "result-receipt", current.result_id)
                    == receipt.model_dump(mode="json"),
                    "Result was already accepted with another receipt",
                )
                require(
                    terminal_input_id is None or current.terminal_input_id == terminal_input_id,
                    "Accepted result has another private terminal input",
                )
                return current.result_id
            self._check_response(current, observed)
            require(
                current.operation == "archive"
                and current.reserved
                and current.profile_id == observed.profile_id
                and current.collection == observed.collection,
                "Isolated run no longer authorizes acceptance",
            )
            if not current.lost_resource:
                _require_workers_retired(db, current)
            require(
                terminal_input_id is None
                or (
                    write_journal is not None
                    and expected is not None
                    and not expected.placement.same_file
                ),
                "Private terminal input identity requires separate accepted journal custody",
            )
            if write_journal is not None:
                require(expected is not None, "Closed journal lacks its Control checkpoint")
                assert expected is not None
                source = expected.fact.source
                _compare_fact_checkpoint(db, expected.fact, source)
                require(
                    self._closed_checkpoint(db, expected.fact, current, expected.placement)
                    == expected
                    and expected.placement.control == control_file,
                    "Closed artifact cursor changed before acceptance",
                )
                append_final_facts(db, expected.fact, source, facts)
                write_journal(db, current)
                if terminal_input_id is not None:
                    self._write_private(db, current, terminal_input_id=terminal_input_id)
            else:
                require(expected is None, "Unverified result supplied publication evidence")
                if receipt.evidence.kind == "lost":
                    require(
                        receipt.evidence.proof == _loss_proof(db, current),
                        "Private loss evidence changed before acceptance",
                    )
                else:
                    require(receipt.evidence.kind == "before_start", "Accepted journal is missing")
                    _require_before_start(db, current)
            next_run = _wait_checkpoint(
                current, current.transition(outcome, reason=None, wait_reason=None)
            )
            diagnostic_id = (
                graph_documents.write(db, "run-diagnostic", diagnostic)
                if diagnostic is not None
                else None
            )
            require(diagnostic_id == receipt.diagnostic_id, "Result diagnostic identity differs")
            settled = _bind_result(db, next_run, receipt)
            _store(db, settled)
            return receipt.result_id

    @contextmanager
    def _control_read(self, factory_id: str) -> Iterator[Connection]:
        """Scope an owner read to one authorized snapshot. Never span a client yield."""
        require(database_path(self.root, control=True).is_file(), "Access denied")
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            require(_project_id(db) == factory_id, "Access denied")
            yield db

    def control_run(self, address: RunAddress) -> Run:
        with self._control_read(address.factory_id) as db:
            return _require_run(db, address.run_id)

    def control_list(
        self, factory_id: str, limit: int | None
    ) -> list[tuple[Run, RunMaintenance | None]]:
        with self._control_read(factory_id) as db:
            runs = [
                _read_run(*row)
                for row in db.execute(
                    "SELECT record,result_id FROM isolated_runs ORDER BY seq LIMIT ?",
                    (limit if limit is not None else -1,),
                )
            ]
            servers = {run.target.server for run in runs if run.target is not None}
            maintenance: dict[str, RunMaintenance] = {}
            if servers:
                # Aliases can share one server. Include reservations outside the requested prefix.
                reserved = Counter(
                    HostTarget.model_validate_json(target).server
                    for (target,) in db.execute(
                        """SELECT json_extract(record,'$.target') FROM isolated_runs
                           WHERE finished_at IS NULL AND reserved=1"""
                    )
                    if target is not None
                )
                draining = {
                    row[0]
                    for row in db.execute("SELECT server FROM isolated_hosts WHERE draining=1")
                }
                maintenance = {
                    server: RunMaintenance(
                        draining=server in draining, reserved_runs=reserved[server]
                    )
                    for server in servers
                }
        return [
            (run, maintenance[run.target.server] if run.target is not None else None)
            for run in runs
        ]

    def read_facts(
        self, address: RunAddress, after: str | None, limit: int | None = None
    ) -> tuple[bool, list[tuple[str, RunUpdate]]]:
        run_id = address.run_id
        with self._control_read(address.factory_id) as db:
            run = db.execute(
                "SELECT finished_at FROM isolated_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if run is None:
                raise Invalid(f"Unknown isolated run: {run_id}")
            position = 0
            if after is not None:
                row = db.execute(
                    "SELECT seq FROM run_observations WHERE run_id=? AND cursor=?", (run_id, after)
                ).fetchone()
                require(row is not None, "Invalid run cursor")
                assert row is not None
                position = int(row[0])
            rows = db.execute(
                """SELECT cursor,payload FROM run_observations
                   WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?""",
                (run_id, position, limit if limit is not None else -1),
            ).fetchall()
        return run[0] is not None, [
            (str(cursor), RunUpdate.model_validate_json(payload)) for cursor, payload in rows
        ]

    def record_answer(
        self, run_id: str, question_id: str, text: str, authorize_failure: bool
    ) -> AnswerCommand:
        require(bool(text.strip()), "Answer must not be blank")
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            require(
                (run.question is None or run.question.id != question_id)
                and (run.answer is None or run.answer.question != question_id)
                and question_id not in run.owner_answer_history,
                "Question identity is ambiguous",
            )
            existing = self._answer_row(db, run_id, question_id)
            if existing is not None:
                require(
                    (existing.answer, existing.authorize_failure) == (text, authorize_failure),
                    "Question already has a different answer",
                )
                return existing
            question = next((item for item in run.questions if item.id == question_id), None)
            now = time.time()
            expiry = run.question_expiry(question_id)
            if expiry is None:
                require(
                    question is not None
                    and question.delivery == "open"
                    and not run.stop_reason
                    and run.result is None,
                    "Question is not open for this run",
                )
                assert question is not None
                require(
                    not authorize_failure or question.purpose == "final-failure",
                    "Final failure was not requested",
                )
                expiry = run.worker_expiry(question, now)
                dispatch_id, epoch = question.dispatch_id, question.epoch
            else:
                require(expiry.kind == "worker", "Question is not open for this run")
                dispatch_id, epoch = expiry.dispatch_id, expiry.epoch
            if expiry is not None:
                updated = run.queue_expiry(expiry)
                if updated != run:
                    _store(db, updated)
            command = AnswerCommand(
                command_id=uuid.uuid4().hex,
                question_id=question_id,
                dispatch_id=dispatch_id,
                epoch=epoch,
                answer=text,
                authorize_failure=authorize_failure,
                state="rejected" if expiry is not None else "recorded",
                reason=TIMEOUT_REASON if expiry is not None else None,
            )
            db.execute(
                "INSERT INTO run_answer_commands VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    question_id,
                    command.command_id,
                    command.dispatch_id,
                    command.epoch,
                    text,
                    int(authorize_failure),
                    command.state,
                    command.reason,
                ),
            )
            _publish_fact(
                db,
                run_id,
                RunUpdate(
                    source_id="answer:" + command.command_id + ":" + command.state,
                    kind="answer_command_" + command.state,
                    data={
                        "question_id": question_id,
                        "command_id": command.command_id,
                        "at": now,
                        **({"reason": command.reason} if command.reason else {}),
                    },
                ),
            )
            return command

    def expire_questions(self, run_id: str) -> Run:
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            if run.target is None or run.result is not None or run.stop_reason:
                return run
            now = time.time()
            updated = run
            if (expiry := run.owner_expiry(now)) is not None and (
                run.answer is None or run.answer.question != expiry.question_id
            ):
                updated = updated.queue_expiry(expiry)
            for question in run.questions:
                if (
                    question.delivery == "open"
                    and (expiry := run.worker_expiry(question, now)) is not None
                    and question.id not in updated.question_expiries
                    and self._answer_row(db, run_id, question.id) is None
                ):
                    updated = updated.queue_expiry(expiry)
            if updated != run:
                _store(db, updated)
            return updated

    def expiry_outcome(self, run_id: str, receipt: ExpiryReceipt) -> Run:
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            command = receipt.command
            stored = run.question_expiries.get(command.question_id)
            if stored == receipt:
                return run
            require(stored == command, "Question expiry receipt differs from the saved command")
            updates: dict[str, object] = {
                "question_expiries": {**run.question_expiries, command.question_id: receipt},
            }
            if receipt.applied:
                updates["stop_reason"] = TIMEOUT_REASON
                _retire_worker_requests(db, run.id, time.time())
            updated = _wait_checkpoint(run, run.model_copy(update=updates))
            _store(db, updated)
            state = "applied" if receipt.applied else "rejected"
            _publish_fact(
                db,
                run.id,
                RunUpdate(
                    source_id=f"expiry:{command.command_id}:{state}",
                    kind=f"answer_expiry_{state}",
                    data={
                        "question_id": command.question_id,
                        "dispatch_id": command.dispatch_id,
                        "command_id": command.command_id,
                    },
                ),
            )
            return updated

    @staticmethod
    def _answer_row(db: Connection, run_id: str, question_id: str) -> AnswerCommand | None:
        row = db.execute(
            f"SELECT {_ANSWER_COMMAND_COLUMNS} FROM run_answer_commands "
            "WHERE run_id=? AND question_id=?",
            (run_id, question_id),
        ).fetchone()
        return Registry._decode_answer(row) if row is not None else None

    @staticmethod
    def _decode_answer(row: tuple[str, str, str, int, str, int, str, str | None]) -> AnswerCommand:
        return AnswerCommand(
            command_id=row[0],
            question_id=row[1],
            dispatch_id=row[2],
            epoch=row[3],
            answer=row[4],
            authorize_failure=bool(row[5]),
            state=row[6],
            reason=row[7],
        )

    def live_answer_states(self, run_ids: Sequence[str]) -> dict[str, dict[str, str]]:
        """Read scheduling hints only. Delivery still loads and verifies the command."""
        if not run_ids:
            return {}
        with read_only(), database(self.root, control=True) as db:
            return {
                run_id: dict(
                    db.execute(
                        """SELECT question_id,state FROM run_answer_commands
                           WHERE run_id=? AND state IN ('recorded','unknown')""",
                        (run_id,),
                    )
                )
                for run_id in run_ids
            }

    def pending_answers(self, run_id: str, *, include_unknown: bool = False) -> list[AnswerCommand]:
        """Deliver recorded answers only. Reconciliation reads both states in one snapshot."""
        with read_only(), database(self.root, control=True) as db:
            rows = db.execute(
                f"SELECT {_ANSWER_COMMAND_COLUMNS} FROM run_answer_commands "
                "WHERE run_id=? AND (state='recorded' OR (? AND state='unknown')) "
                "ORDER BY state, question_id",
                (run_id, include_unknown),
            )
            return [self._decode_answer(row) for row in rows]

    def begin_owner_answer_delivery(self, observed: Run, source: FactSource) -> OwnerAnswerDelivery:
        with self._write() as db:
            _, run = _fact_checkpoint(db, source, deferred_start=True)
            self._check_response(run, observed)
            reply = run.answer
            if (
                reply is None
                or observed.answer != reply
                or run.question is None
                or run.question.id != reply.question
                or run.stop_reason
                or run.result is not None
                or run.pending_expiry is not None
            ):
                raise StaleCheckpoint("Owner answer no longer targets the active question")
            pending = run.owner_answer_delivery
            if pending is not None and pending.question_id == reply.question:
                raise StaleCheckpoint("Owner answer submission already requires reconciliation")
            delivery = OwnerAnswerDelivery(
                source=source, question_id=reply.question, nonce=uuid.uuid4().hex
            )
            self._write_private(db, run, owner_answer_delivery=delivery)
            return delivery

    def reconcile_owner_answer_delivery(
        self, expected: OwnerAnswerDelivery, *, published: bool
    ) -> None:
        """Record exact publication or clear after an independently proved non-write."""
        with self._write() as db:
            _, run = _fact_checkpoint(db, expected.source, deferred_start=True)
            if (
                run.owner_answer_delivery != expected
                or run.answer is None
                or run.answer.question != expected.question_id
            ):
                raise StaleCheckpoint("Owner answer delivery changed")
            receipt = expected.model_copy(update={"confirmed": True}) if published else None
            self._write_private(db, run, owner_answer_delivery=receipt)

    def begin_answer_delivery(self, observed: Run, command: AnswerCommand) -> None:
        """Fence a send before the effect. An uncertain send stays for reconciliation."""
        with self._write() as db:
            run = _require_run(db, observed.id)
            self._check_response(run, observed)
            current = self._answer_row(db, run.id, command.question_id)
            question = next(
                (item for item in run.questions if item.id == command.question_id), None
            )
            if (
                command.state != "recorded"
                or not run.reserved
                or run.stop_reason
                or run.result is not None
                or run.pending_expiry is not None
                or current != command
                or question is None
                or question.delivery != "open"
                or (question.dispatch_id, question.epoch) != (command.dispatch_id, command.epoch)
            ):
                raise StaleCheckpoint("Answer command no longer targets the open question")
            db.execute(
                "UPDATE run_answer_commands SET state='unknown' WHERE run_id=? AND question_id=?",
                (run.id, command.question_id),
            )

    def answer_outcome(
        self,
        run_id: str,
        command: AnswerCommand,
        state: str,
        reason: str | None = None,
        *,
        observed: Run | None = None,
        only_if_recorded: bool = False,
    ) -> None:
        require(state in {"unknown", "accepted", "rejected"}, "Invalid answer outcome")
        with self._write(reserve=False) as db:
            if observed is not None:
                self._check_response(_require_run(db, run_id), observed)
            current = self._answer_row(db, run_id, command.question_id)
            require(
                current is not None and current.command_id == command.command_id,
                "Answer command changed",
            )
            assert current is not None
            if only_if_recorded and current.state != "recorded":
                # A receiver could have claimed this answer since the observation.
                return
            if current.state == state and state != "unknown":
                return
            require(
                current.state in {"recorded", "unknown"},
                "Answer outcome is already terminal",
            )
            db.execute(
                "UPDATE run_answer_commands SET state=?,reason=? WHERE run_id=? AND question_id=?",
                (state, reason, run_id, command.question_id),
            )
            if state == "unknown":
                _publish_fact(
                    db,
                    run_id,
                    RunUpdate(
                        source_id="answer:" + command.command_id + ":ledger",
                        kind="answer_ledger_recorded",
                        data={
                            "question_id": command.question_id,
                            "command_id": command.command_id,
                        },
                    ),
                )
            _publish_fact(
                db,
                run_id,
                RunUpdate(
                    source_id="answer:" + command.command_id + ":" + state,
                    kind="answer_" + state,
                    data={
                        "question_id": command.question_id,
                        "command_id": command.command_id,
                        "reason": reason,
                    },
                ),
            )

    def existing(self, request: Request, config_path: str) -> Run | None:
        """Check a retry without re-reading mutable checkout inputs."""
        if not database_path(self.root, control=True).is_file():
            return None
        with read_only(), database(self.root, control=True) as db:
            return self._retry(db, request, config_path)

    def project_id(self, *, create: bool = False) -> str | None:
        if not create and not database_path(self.root, control=True).is_file():
            return None
        if create:
            with database(self.root, control=True) as db:
                db.execute(
                    "INSERT OR IGNORE INTO isolated_project VALUES (1, ?)", (uuid.uuid4().hex,)
                )
                return _project_id(db)
        with read_only(), database(self.root, control=True) as db:
            return _project_id(db)

    @staticmethod
    def _retry(db: Connection, request: Request, config_path: str) -> Run | None:
        row = db.execute(
            "SELECT record,result_id FROM isolated_runs WHERE request_key=?", (request.key,)
        ).fetchone()
        if row is None:
            return None
        original = _read_run(*row)
        require(
            original.request == request and original.config_path == config_path,
            "Request key already belongs to different inputs",
        )
        return original

    def require_predecessor(self, predecessor: str | None) -> None:
        if predecessor is not None:
            with read_only(), database(self.root, control=True) as db:
                parent = _public_predecessor(db, predecessor)
                if parent.result is not None and parent.result.accepted_sha is not None:
                    require_public_base(self.root, parent.result.accepted_sha, _private_bases(db))

    def require_public_base(self, commit: str) -> None:
        known: tuple[str, ...] = ()
        if database_path(self.root, control=True).is_file():
            with read_only(), database(self.root, control=True) as db:
                known = _private_bases(db)
        require_public_base(self.root, commit, known)

    def submit(self, request: Request, config_path: str, new: Callable[[], Run]) -> Run:
        with reservation(self.root), database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if existing := self._retry(db, request, config_path):
                return existing
            if request.predecessor is not None:
                _public_predecessor(db, request.predecessor)
            run = new()
            if run.original_head is not None:
                require_public_base(self.root, run.original_head, _private_bases(db))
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
            db.execute("INSERT OR IGNORE INTO isolated_project VALUES (1, ?)", (uuid.uuid4().hex,))
            _store(db, run)
            return run

    def get(self, run_id: str) -> Run:
        require(database_path(self.root, control=True).is_file(), f"Unknown isolated run: {run_id}")
        with read_only(), database(self.root, control=True) as db:
            return _require_run(db, run_id)

    def receiver_identity(self, run_id: str) -> tuple[Run, str | None]:
        """Read the reservation and its issuing project from the same Control snapshot."""
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            return _require_run(db, run_id), _project_id(db)

    def receipt_authority(self, run: Run) -> tuple[ReceiptOwner, ReceiptInput]:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            return _receipt_authority(db, run)

    def loss_proof(self, run: Run) -> LostProof:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            self._check_response(_require_run(db, run.id), run)
            return _loss_proof(db, run)

    def check_before_start(self, observed: Run) -> None:
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            current = _require_run(db, observed.id)
            self._check_response(current, observed)
            _require_before_start(db, current)

    def lookup(self, run_id: str) -> Run | None:
        if not database_path(self.root, control=True).is_file():
            return None
        with read_only(), database(self.root, control=True) as db:
            return _find(db, run_id)

    def poll(
        self, *, reserved_only: bool, include_publications: bool
    ) -> tuple[list[Run], Sequence[Run]]:
        """Read Host scheduling hints on one fresh connection, closed before any work."""
        if not database_path(self.root, control=True).is_file():
            return [], ()
        with read_only(), database(self.root, control=True) as db:
            runs = _open(db, reserved_only=reserved_only)
            return runs, _pending_publication(db) if include_publications else ()

    def list(self, *, open_only: bool = False) -> list[Run]:
        if not database_path(self.root, control=True).is_file():
            return []
        with read_only(), database(self.root, control=True) as db:
            if open_only:
                return _open(db)
            return [
                _read_run(record, result_id)
                for record, result_id in db.execute(
                    "SELECT record,result_id FROM isolated_runs ORDER BY seq"
                )
            ]

    def inferred_pr_base(self, run: Run) -> str | None:
        branch = run.source_branch
        if branch is None or run.predecessor is None:
            return branch
        with read_only(), database(self.root, control=True) as db:
            return infer_pr_base(branch, _predecessor_branches(db, run.predecessor))

    def pending_publication(self) -> Sequence[Run]:
        if not database_path(self.root, control=True).is_file():
            return []
        with read_only(), database(self.root, control=True) as db:
            return _pending_publication(db)

    def record_publication_failure(self, run_id: str, reason: str) -> None:
        self.change(
            run_id,
            lambda run: (
                run
                if run.requested_delivery_done
                else run.model_copy(update={"delivery_error": reason})
            ),
        )

    def change(
        self, run_id: str, update: Callable[[Run], Run], *, facts: Sequence[RunUpdate] = ()
    ) -> Run:
        with self._write() as db:
            before = _require_run(db, run_id)
            updated = update(before)
            after = before if updated == before else _wait_checkpoint(before, updated)
            if after != before:
                _store(db, after)
            for fact in facts:
                require(fact.kind != "checkpoint", "Checkpoint observations belong to Control")
                _publish_fact(db, run_id, fact)
            return after

    def checkpoint_owner_apply(
        self, run_id: str, expected: ApplyIntent | None, intent: ApplyIntent | None
    ) -> Run:
        def checkpoint(current: Run) -> Run:
            require(
                current.mode == "worktree"
                and current.finished_at is not None
                and current.owner_apply == expected
                and (intent is None or intent.result_id == current.result_id),
                "Worktree apply intent changed",
            )
            return current.model_copy(update={"owner_apply": intent})

        return self.change(run_id, checkpoint)

    def apply(
        self,
        observed: Run,
        update: Callable[[Run], Run],
        *,
        facts: Sequence[RunUpdate] = (),
        local_worktree_recovery: bool = False,
    ) -> Run:
        """Validate a response in the same transaction that applies its result."""

        def checked(current: Run) -> Run:
            self._check_response(current, observed, local_worktree_recovery=local_worktree_recovery)
            return update(current)

        return self.change(observed.id, checked, facts=facts)

    @staticmethod
    def _check_response(
        current: Run, observed: Run, *, local_worktree_recovery: bool = False
    ) -> None:
        # Host may observe receiver exit or restart during the owner's recovery.
        same_stage = current.stage == observed.stage or (
            local_worktree_recovery
            and (observed.operation, current.operation) in _LOCAL_RECOVERY_TRANSITIONS
            and current.definition_sha256 == observed.definition_sha256
            and current.result is None
        )
        if (
            not same_stage
            or current.reserved != observed.reserved
            or current.finished_at != observed.finished_at
            or current.target != observed.target
            or current.resource_id != observed.resource_id
            or current.copy_grant != observed.copy_grant
            or current.create_intent != observed.create_intent
            or current.start_attempt_id != observed.start_attempt_id
            or current.start_confirmed != observed.start_confirmed
            or current.lost_resource != observed.lost_resource
            or current.result != observed.result
            or current.cleanup_requested != observed.cleanup_requested
            or current.delete_requested != observed.delete_requested
            or current.stop_reason != observed.stop_reason
            or current.pending_expiry != observed.pending_expiry
        ):
            raise StaleCheckpoint("Isolated run changed while its environment was being checked")

    def admit(
        self,
        limit: Callable[[Run], int],
        reachability: Mapping[ConnectionKey, Reachability] | None = None,
        *,
        verify_predecessor: Callable[[Run], None] | None = None,
    ) -> dict[ConnectionKey, HostTarget]:
        """Reserve eligible runs and return groups needing a transport check."""
        if not database_path(self.root, control=True).is_file():
            return {}
        locations = bound_project_locations(self.root)
        if locations is not None:
            require(
                physical_checkout(self.root) == locations.workspace,
                "Control checkout changed before run admission",
            )
        candidates, readiness = self._check_queued_readiness(limit, verify_predecessor)
        with reservation(self.root), database(self.root, control=True) as db:
            for run_id, candidate in candidates.items():
                predecessor = candidate.predecessor
                if predecessor is not None and isinstance(readiness[run_id], int):
                    assert candidate.base is not None
                    try:
                        verify_accepted_ref(self.root, predecessor, candidate.base.commit)
                    except (OSError, ValueError) as exc:
                        readiness[run_id] = str(exc)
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
            # Admission changes slots and wait reasons, never private inputs or result receipts.
            known: tuple[str, ...] | None = None
            probes: dict[ConnectionKey, HostTarget] = {}
            for run in active:
                if run.reserved or run.result or run.operation != "queue" or run.admission_blocked:
                    continue
                try:
                    candidate = self._candidate(db, run)
                    if (
                        candidate.base is not None
                        and candidate.predecessor is None
                        and candidate.private_input is None
                    ):
                        known = _private_bases(db) if known is None else known
                        if known or (self.root / ".git").exists():
                            require_public_base(self.root, candidate.base.commit, known)
                    if candidate.base is not None and candidate != candidates.get(run.id):
                        continue
                    capacity = readiness[run.id] if candidate.base is not None else None
                except (OSError, ValueError) as exc:
                    candidate, capacity = run, str(exc)
                if isinstance(capacity, str):
                    candidate = _input_wait(candidate, "configuration", capacity)
                elif candidate.base is not None:
                    target = candidate.target
                    server = (
                        self._server(db, target.server) if target is not None else ServerState()
                    )
                    if target is not None and registry_invalid:
                        server = ServerState(
                            capacity=HostCapacity(invalid=True), draining=server.draining
                        )
                    # A busy shared checkout skipped qualification. Keep its original inputs.
                    candidate = self._reserve(
                        db,
                        run if capacity is None else candidate,
                        capacity,
                        reserved,
                        server,
                        server_slots[target.server] if target is not None else 0,
                        reachability or {},
                        probes,
                        locations,
                    )
                if run != candidate:
                    candidate = _wait_checkpoint(run, candidate)
                    _store(db, candidate)
                if candidate.reserved:
                    reserved += 1
                    if candidate.target is not None:
                        server_slots[candidate.target.server] += 1
            return probes

    def _check_queued_readiness(
        self,
        limit: Callable[[Run], int],
        verify_predecessor: Callable[[Run], None] | None,
    ) -> tuple[dict[str, Run], dict[str, int | str | None]]:
        # Qualification can query Docker or an OpenSandbox stand. Close the read
        # snapshot first, and compare the exact candidate under the admission write.
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            shared_busy = _shared_checkout_busy(db)
            candidates: dict[str, Run] = {}
            for run in _open(db):
                if run.reserved or run.result or run.operation != "queue" or run.admission_blocked:
                    continue
                try:
                    candidate = self._candidate(db, run)
                    if candidate.base is not None:
                        candidates[run.id] = candidate
                except OSError, ValueError:
                    continue  # The write turn records the current queue error.
        readiness: dict[str, int | str | None] = {}
        for run_id, candidate in candidates.items():
            try:
                readiness[run_id] = (
                    None if candidate.mode == "shared" and shared_busy else limit(candidate)
                )
            except (OSError, ValueError) as exc:
                readiness[run_id] = str(exc)

        # Complete slow qualifications for every candidate before checking custody.
        for run_id, candidate in candidates.items():
            if candidate.predecessor is None or not isinstance(readiness[run_id], int):
                continue
            try:
                require(verify_predecessor is not None, "Predecessor custody was not verified")
                assert verify_predecessor is not None
                verify_predecessor(candidate)
            except (OSError, ValueError) as exc:
                readiness[run_id] = str(exc)
        return candidates, readiness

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
            if not database_path(self.root, control=True).is_file():
                return ServerState()
            with read_only(), database(self.root, control=True) as db:
                return self._server(db, target.server)
        with database(self.root, control=True) as db:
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
        parent = _public_predecessor(db, run.predecessor, child=run.id)
        if parent.finished_at is not None and (
            parent.result is None or not parent.result.accepted_sha
        ):
            outcome = parent.result.outcome if parent.result is not None else "unknown"
            return _input_wait(
                run,
                "dependency",
                f"Predecessor {parent.id} ended {outcome}. "
                f"Use runs after {run.id} NEW_ID or runs stop {run.id} REASON.",
            )
        if (
            parent.finished_at is None
            or parent.result is None
            or parent.result.accepted_sha is None
        ):
            return _input_wait(run, "dependency", f"Waiting for accepted run {parent.id}")
        require(parent.result_id is not None, "Predecessor has no accepted result receipt")
        assert parent.result_id is not None
        # This transaction fences the SQLite identity verified by the application reader.
        receipt = ResultReceipt.model_validate_json(
            json.dumps(graph_documents.read(db, "result-receipt", parent.result_id))
        )
        owner, accepted = _receipt_authority(db, parent)
        require(
            (receipt.owner, receipt.input, receipt.result) == (owner, accepted, parent.result)
            and receipt.private_start is None,
            "Predecessor receipt differs from the accepted public result",
        )
        return run.model_copy(
            update={
                "base": Base(commit=parent.result.accepted_sha, branch=run.source_branch),
                "predecessor_result_id": parent.result_id,
            }
        )

    def compare_predecessor(self, run: Run) -> None:
        """Fence checkout preparation against the exact verified dependency."""
        with read_only(), database(self.root, control=True) as db:
            db.execute("BEGIN")
            current = _require_run(db, run.id)
            candidate = self._candidate(db, current)
            expected = (run.predecessor, run.predecessor_result_id, run.base)
            require(
                current.reserved
                and (current.predecessor, current.predecessor_result_id, current.base) == expected
                and (candidate.predecessor, candidate.predecessor_result_id, candidate.base)
                == expected,
                "Predecessor was retargeted after verification",
            )

    @staticmethod
    def _reserve(
        db: Connection,
        run: Run,
        limit: int | None,
        slots: int,
        server: ServerState,
        host_slots: int,
        reachable: Mapping[ConnectionKey, Reachability],
        probes: dict[ConnectionKey, HostTarget],
        locations: ProjectLocations | None,
    ) -> Run:
        if run.mode == "shared" and _shared_checkout_busy(db):
            return run.model_copy(
                update={"reason": "Shared checkout is in use", "wait_reason": "project_slot"}
            )
        if limit is None:
            return run  # Shared became available after readiness was checked.
        target = run.target
        reason = slot_reason(limit, slots, server, host_slots, target.name if target else None)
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
        grant = None
        if locations is not None and run.mode == "shared":
            grant = copy_grant(locations, locations.workspace, run.id)
            if not grant.acquire():
                return run.model_copy(
                    update={"reason": "Physical checkout is in use", "wait_reason": "project_slot"}
                )
        return run.transition(
            "admitted",
            reserved=True,
            copy_grant=grant,
            admitted_at=time.time(),
            reason=None,
            wait_reason=None,
        )

    def reserve_copy(self, observed: Run, workspace: Path) -> Run:
        """A newly created independent checkout gets its grant before execution."""
        locations = bound_project_locations(self.root)
        if locations is None:
            return observed
        checkout = physical_checkout(workspace)
        docker = observed.docker_approval is not None
        if docker:
            directory = storage_directory(
                self.root, f"{ISOLATED_RUN_MEMORY}/{observed.id}", control=True
            )
            require(
                not checkout.linked and workspace == directory / "checkout",
                "Detached Docker checkout differs from the run-owned standalone copy",
            )
        require(
            docker
            or checkout == locations.workspace
            or checkout.linked
            and checkout.common_dir == locations.workspace.common_dir,
            "Local resource belongs to a different Git repository",
        )
        grant = copy_grant(locations, checkout, observed.id)

        def reserve(run: Run) -> Run:
            require(
                run.reserved
                and (run.resource_id == checkout.root.path or docker and run.resource_id is None),
                "Local resource differs from the reserved Control binding",
            )
            if run.copy_grant is not None:
                require(run.copy_grant == grant, "Physical checkout reservation changed")
                grant.verify()
                return run
            require(run.mode == "worktree" or docker, "Shared run needs its admission reservation")
            require(grant.acquire(), "Physical checkout is in use")
            return run.model_copy(update={"copy_grant": grant})

        return self.apply(observed, reserve)

    def reserve_task_copy(self, run_id: str, task: str, workspace: Path) -> CopyGrant:
        from factory.isolated_runs import worktree

        locations = bound_project_locations(self.root)
        require(locations is not None, "Task checkout requires an installed project")
        assert locations is not None
        owner = locations.project.checkout.root.directory
        checkout = worktree.verify_linked_detached(owner, workspace)
        grant = copy_grant(locations, checkout, run_id)
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            require(
                run.reserved
                and not run.stop_reason
                and run.result is None
                and run.mode == "worktree"
                and run.target is None
                and run.intake is not None
                and run.copy_grant is not None
                and workspace == worktree.task_location(owner, run, task),
                "Task checkout differs from the active Worktree reservation",
            )
            previous = run.task_copy_grants.get(task)
            require(previous is None or previous == grant, "Task checkout reservation changed")
            if previous is None:
                require(grant.acquire(), "Task checkout is already reserved")
                _store(
                    db,
                    run.model_copy(
                        update={"task_copy_grants": {**run.task_copy_grants, task: grant}}
                    ),
                )
            grant.verify()
        return grant

    def stop(self, run_id: str, reason: str) -> Run:
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            if run.finished_at is not None or run.result or run.stop_reason:
                return run
            now = time.time()
            if not run.reserved:
                require(
                    run.operation == "queue"
                    and run.observer_pending is None
                    and not run.start_requested
                    and not run.start_confirmed
                    and run.journal is None
                    and run.started_at is None
                    and not run.worker_admissions
                    and run.create_intent is None,
                    "Unreserved run still has unverified writer authority",
                )
                _require_before_start(db, run)
                if (locations := bound_project_locations(self.root)) and run.mode == "shared":
                    # A controller may have died after writing the marker but before admission.
                    copy_grant(locations, locations.workspace, run.id).release()
                stopped = run.transition(
                    "cancelled",
                    result=Result(outcome="cancelled", reason=reason),
                    stop_reason=reason,
                    finished_at=now,
                )
            else:
                stopped = run.model_copy(update={"stop_reason": reason})
            stopped = _wait_checkpoint(run, stopped)
            if not run.reserved:
                stopped = _bind_result(db, stopped, _before_start_receipt(db, stopped))
            _store(db, stopped)
            _publish_fact(
                db,
                run_id,
                RunUpdate(
                    source_id="control:stop-requested",
                    kind="stop_requested",
                    data={"reason": reason},
                ),
            )
            _retire_worker_requests(db, run_id, now)
            return stopped

    def retarget(self, run_id: str, new_parent: str) -> Run:
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            require(
                run.operation == "queue" and not run.reserved and run.predecessor,
                "Only a waiting dependent run can change its predecessor",
            )
            require(run.finished_at is None, "Run is already closed")
            require(run.private_input is None, "Cannot retarget a private Worktree")
            parent = _public_predecessor(db, new_parent, child=run.id)
            known = _private_bases(db)
            if (
                parent.result is not None
                and parent.result.accepted_sha is not None
                and (known or (self.root / ".git").exists())
            ):
                require_public_base(self.root, parent.result.accepted_sha, known)
            revised = run.model_copy(
                update={
                    "predecessor": new_parent,
                    "predecessor_result_id": None,
                    "base": None,
                    "reason": f"Waiting for {new_parent}",
                }
            )
            _store(db, revised)
            return revised

    def worker_lease(self, lease: Lease, limit: int) -> bool:
        with self._write(reserve=False) as db:
            run = _require_run(db, lease.run_id)
            if (
                not run.reserved
                or run.stop_reason
                or run.result
                or run.pending_expiry is not None
                or (run.target is not None and not run.start_confirmed)
            ):
                return False
            return request_worker_slot(
                db, lease.run_id, lease.dispatch, lease.pool, "isolated", limit
            )

    def request_worker_slot(self, ticket: WorkerTicket, limit: int) -> bool:
        with self._write() as db:
            run = _worker_run(db, ticket)
            previous = run.worker_admissions.get(ticket.dispatch_id)
            require(previous is None or previous.ticket == ticket, "Worker ticket changed")
            if (
                not run.reserved
                or run.stop_reason
                or run.result is not None
                or run.pending_expiry is not None
            ):
                return False
            granted = request_worker_slot(
                db, run.id, ticket.dispatch_id, ticket.pool, "isolated", limit
            )
            if previous is None:
                _store_worker(db, run, WorkerAdmission(ticket=ticket))
            return granted

    def checkpoint_workers(
        self, observed: Run, project_id: str, evidence: Sequence[WorkerEvidence]
    ) -> tuple[Run, set[WorkerEvidence]]:
        """Read current admissions and identify exact replays in one Control snapshot."""
        with self._write() as db:
            require(_project_id(db) == project_id, "Observation belongs to another Runtime binding")
            current = _require_run(db, observed.id)
            self._check_response(current, observed)
            confirmed: set[WorkerEvidence] = set()
            counts = Counter(item.ticket.dispatch_id for item in evidence)
            for item in evidence:
                ticket = item.ticket
                admission = current.worker_admissions.get(ticket.dispatch_id)
                # A crash can leave a granted slot after the proof was committed.
                terminal = item.status in {"effects_stopped", "not_created"}
                expected = "released" if terminal else "granted"
                # Multiple records for one ticket must still be applied in order.
                if (
                    counts[ticket.dispatch_id] == 1
                    and admission is not None
                    and admission.ticket == ticket
                    and admission.binding == item.binding
                    and admission.evidence == item
                    and _matches_worker(current, ticket, project_id)
                ):
                    slot = _worker_slot(db, current.id, ticket.dispatch_id)
                    if slot and slot[0] == expected and (not terminal or slot[1] is not None):
                        confirmed.add(item)
            return current, confirmed

    def confirm_worker_binding(self, ticket: WorkerTicket, binding: WorkerBinding) -> None:
        with self._write(reserve=False) as db:
            run = _worker_run(db, ticket)
            admission = _worker_admission(db, run, ticket)
            require(
                admission.binding is None or admission.binding == binding,
                "Worker session binding changed",
            )
            if admission.binding is None:
                require(
                    admission.evidence is None or admission.evidence.status != "not_created",
                    "A worker proved uncreated cannot bind",
                )
                _store_worker(db, run, admission.model_copy(update={"binding": binding}))

    def check_worker_grant(
        self, ticket: WorkerTicket, *, binding: WorkerBinding | None = None
    ) -> None:
        observer = self._observer_write.get()
        fence = nullcontext() if observer is None else observer[1]()
        remaining = observer[2] if observer is not None else None
        with fence, read_only(), self._timed_database(remaining) as db:
            db.execute("BEGIN")
            if observer is not None:
                self._require_observer_active(db, observer[0])
            run = _worker_run(db, ticket)
            admission = _worker_admission(db, run, ticket)
            require(
                run.reserved
                and not run.stop_reason
                and run.result is None
                and run.pending_expiry is None
                and (binding is None or admission.binding == binding)
                and (
                    admission.evidence is None
                    or admission.evidence.status not in {"effects_stopped", "not_created"}
                ),
                "Worker reservation no longer admits launches",
            )
            _observation_write_time(remaining)

    def reconcile_worker(self, observation: WorkerEvidence) -> WorkerEvidence:
        ticket = observation.ticket
        with self._write(reserve=False) as db:
            run = _worker_run(db, ticket)
            admission = _worker_admission(
                db, run, ticket, unstarted=observation.status == "not_created"
            )
            previous = admission.evidence
            if (
                observation.status in {"active", "unknown"}
                and observation.binding is None
                and admission.binding is not None
            ):
                # A compact view may predate the binding RPC on the same grant.
                return previous or observation
            require(admission.binding == observation.binding, "Worker observation binding differs")
            if previous is not None and previous.status in {"effects_stopped", "not_created"}:
                require(
                    observation.status in {"active", "unknown"} or previous == observation,
                    "Worker cessation evidence conflicts",
                )
                return previous
            if previous != observation:
                _store_worker(db, run, admission.model_copy(update={"evidence": observation}))
            return observation

    def release_worker_slot(self, observation: WorkerEvidence) -> None:
        ticket = observation.ticket
        with self._write(reserve=False) as db:
            run = _worker_run(db, ticket)
            admission = _worker_admission(
                db, run, ticket, unstarted=observation.status == "not_created"
            )
            require(
                observation.status in {"effects_stopped", "not_created"}
                and admission.evidence == observation,
                "Worker slot requires current cessation evidence",
            )
            db.execute(
                """UPDATE worker_requests SET status='released',released_at=COALESCE(released_at,?)
                WHERE run_id=? AND dispatch_id=? AND source='isolated'""",
                (time.time(), run.id, ticket.dispatch_id),
            )

    def pause_worker_requests(self, run_id: str, dispatches: Sequence[str] | None = None) -> None:
        with self._write(reserve=False) as db:
            if dispatches is None:
                _pause_worker_requests(db, run_id)
            else:
                db.executemany(
                    """UPDATE worker_requests SET ready=0
                    WHERE run_id=? AND dispatch_id=? AND status='waiting'""",
                    ((run_id, dispatch) for dispatch in dispatches),
                )

    def release_workers(self, run_id: str, dispatches: Sequence[str]) -> None:
        if dispatches:
            with self._write(reserve=False) as db:
                now = time.time()
                db.executemany(
                    """UPDATE worker_requests SET status='released',released_at=COALESCE(released_at,?)
                    WHERE run_id=? AND dispatch_id=? AND source='isolated'""",
                    ((now, run_id, dispatch_id) for dispatch_id in dispatches),
                )

    def worker_waits(self, run_id: str) -> dict[str, tuple[WaitSpan, ...]]:
        with read_only(), database(self.root, control=True) as db:
            return read_worker_waits(db, run_id)

    def finalize(
        self, run_id: str, *, observed: Run | None = None, release_hold: str | None = None
    ) -> Run:
        with database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            run = _require_run(db, run_id)
            require(run.observer_pending is None, "Observation retirement is unproved")
            if run.finished_at is not None:
                return run
            if observed is not None:
                self._check_response(run, observed)
                require(run.result_id == observed.result_id, "Finalization receipt changed")
            require(run.result is not None and run.result_id is not None, "Run receipt is missing")
            assert run.result is not None
            _require_workers_retired(db, run)
            if run.copy_grant is not None:
                require(run.operation == "record-outcome", "Physical checkout awaits finalization")
                locations = bound_project_locations(self.root)
                require(
                    locations is not None
                    and run.copy_grant == copy_grant(locations, run.copy_grant.checkout, run.id),
                    "Physical checkout belongs to another Controller",
                )
                # This positive terminal checkpoint was committed before finalize began.
                run.copy_grant.release()
                if run.result.outcome == "completed":
                    assert locations is not None
                    for grant in run.task_copy_grants.values():
                        require(
                            grant == copy_grant(locations, grant.checkout, run.id),
                            "Task checkout belongs to another Controller",
                        )
                        grant.release()
            finished = run.model_copy(
                update={
                    "reserved": False,
                    "finished_at": time.time(),
                    "reason": release_hold,
                    "wait_reason": None,
                }
            )
            finished = _wait_checkpoint(run, finished)
            if run.mode == "shared":
                db.execute(
                    """UPDATE runs SET current=0 WHERE run_id=? AND
                    current=1 AND sha256 IS NOT NULL AND status IN ('completed','cancelled')""",
                    (run_id,),
                )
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
