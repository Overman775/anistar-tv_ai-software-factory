"""SQLite observation snapshots and per-receiver offsets."""

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_records,
    graph_state,
    review_db,
    workflow_db,
)
from factory.database.sqlite.adapter import project_store
from factory.database.sqlite.isolated_run_registry import _find, read_worker_waits
from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.lesson_hits import read_hits
from factory.database.sqlite.sqlite_lesson_trace_repository import SEARCH_FIELDS
from factory.database.sqlite.sqlite_result_receipt import operational_receipt
from factory.database.sqlite.sqlite_teacher_job_repository import load_job
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.isolated_runs.archive_files import ReceiptWaits, ResultReceipt
from factory.isolated_runs.binding import source_binding
from factory.isolated_runs.scheduler import wait_totals
from factory.processes.records import ProcessState
from factory.review.report_versions import ReviewRequest, evidence_requests
from factory.runtime.contracts import CorrectionRecord, ExecutionReceipt, LedgerEvent
from factory.runtime.knowledge.lesson_trace_repository import SearchRow
from factory.runtime.observability.acp_tools import summarize_tools
from factory.runtime.observability.acpx_usage import (
    ArchiveUsage,
    collect,
    native_usage,
    review_usage_sessions,
)
from factory.runtime.observability.export_feed import (
    CheckObservation,
    Correction,
    EpicObservation,
    ExportEvent,
    LessonApplication,
    MissingObservationSource,
    ObservationSource,
    ProcessUsageObservation,
    RunEvent,
    RunObservation,
    RunUsageEvidence,
    RunWaitObservation,
    SearchObservation,
    TeacherObservation,
    TraceCursor,
    TransportCall,
)
from factory.runtime.observability.observations import ReportReference
from factory.runtime.observability.usage import archived_receipts
from factory.runtime.state_io import parse_state
from factory.runtime.workflow_core import require

# Preserve queued-source errors for deleted rows, but never select records from a
# managed journal that has not been accepted. Eligibility remains O1's rule.
_ELIGIBLE = """f.eligible=1 AND NOT EXISTS (
    SELECT 1 FROM runs r
    WHERE r.origin='managed' AND r.run_id=CASE f.kind
        WHEN 'run' THEN f.ref
        WHEN 'search' THEN (SELECT s.run_id FROM lesson_searches s WHERE s.id=f.ref)
        WHEN 'teacher' THEN (SELECT j.incident FROM teacher_jobs j
                             WHERE j.id=f.ref AND j.kind='accept')
    END AND r.run_id NOT IN (SELECT run_id FROM closed_runs)
)"""


def exists(root: Path) -> bool:
    return workflow_db.database_path(root).is_file()


def checkpoint(root: Path, key: str) -> tuple[TraceCursor, int]:
    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT seq,span_offset,pending_digest FROM telemetry_offsets WHERE receiver=?", (key,)
        ).fetchone()
        until = db.execute(
            f"SELECT coalesce(max(seq),0) FROM telemetry_feed f WHERE {_ELIGIBLE}"
        ).fetchone()[0]
    return TraceCursor(*row) if row else TraceCursor(), until


def _transports(
    db: sqlite3.Connection, run: str, events: list[LedgerEvent], *, closed: bool
) -> list[TransportCall]:
    calls: dict[tuple[str, str], TransportCall] = {}
    recovered = {
        (event.get("dispatch_id"), event.get("stdout")): event["recovered_stdout"]
        for event in events
        if event["event"] == "transport_returned" and event.get("recovered_stdout")
    }
    for ordinal, record in enumerate(events):
        event, at = record["event"], record["at"]
        if event not in {"transport_requested", "transport_interrupted", "transport_returned"}:
            continue
        node, dispatch = record.get("node"), record.get("dispatch_id")
        op, output = record.get("operation"), record.get("stdout")
        code, status = record.get("exit_code"), record.get("status")
        if (
            not output
            or not dispatch
            or not node
            or op not in ("create", "prompt", "show", "status", "close", "cancel")
        ):
            continue
        key = dispatch, output
        if event == "transport_requested":
            call = TransportCall(ordinal, dispatch, node, op, at)
            calls[key] = call
            if op == "prompt":
                stream = recovered.get(key, output)
                blob = _artifact_checksum(db, run, stream, "stdout", dispatch, closed=closed)
                if blob:
                    call.tools = summarize_tools(artifacts.contents(db, run, stream, blob))
        elif (pending := calls.get(key)) is not None and pending.operation == op:
            pending.end, pending.exit_code, pending.stale = at, code, status == "stale"
            if event == "transport_interrupted":
                pending.outcome = "interrupted"
            elif code is not None:
                pending.outcome = "success" if code == 0 else "failure"
    return list(calls.values())


def _review_checks(
    db: sqlite3.Connection, requests: Mapping[str, ReviewRequest], receipt: ResultReceipt
) -> tuple[list[CheckObservation], tuple[str, ...]]:
    checks = []
    incomplete = False
    require(
        {ref.review_id for ref in receipt.reviews} == requests.keys(),
        "Missing or unrelated linked Review cut",
    )
    for ref in receipt.reviews:
        review = ref.review_id
        expected = requests[review]
        require(ref.reports == expected.reports, "Receipt Review reports differ")
        cut, originals = review_db.read_cut_evidence(db, review, ref.cut_id, expected)
        facts = review_db.read_boundary(db, cut).state.facts
        incomplete |= bool(facts.get("executing") or facts.get("followup_executing"))
        for execution, original in originals.items():
            stage = original.stage
            if stage["launched"] is None:
                incomplete = True
            if stage["launched"] is not True:
                continue
            timing = stage.get("timing")
            checks.append(
                CheckObservation(
                    execution,
                    original.receipt["attempt_id"],
                    review,
                    stage["id"],
                    timing["start"] if timing else None,
                    timing["end"] if timing else None,
                    stage["status"],
                    original.command["exit_code"],
                    review,
                )
            )
    return checks, (("Incomplete linked Code Review command evidence",) if incomplete else ())


def _archived_review_checks(
    root: Path,
    db: sqlite3.Connection,
    run: str,
    events: list[LedgerEvent],
    receipt: ResultReceipt | None,
) -> tuple[list[CheckObservation], tuple[str, ...]]:
    if not (receipt and receipt.reviews) and not any(
        entry["event"] in {"review_linked", "review_reconciled"} for entry in events
    ):
        return [], ()
    try:
        requests, _ = evidence_requests(parse_state(graph_state.read(db, run)))
        if not requests and not (receipt and receipt.reviews):
            return [], ()
        require(receipt is not None, "Review cut requires an accepted project receipt")
        assert receipt is not None
        with review_db.database(root) as review:
            review.execute("BEGIN")
            return _review_checks(review, requests, receipt)
    except OSError, ValueError, sqlite3.Error, KeyError, TypeError:
        return [], ("Accepted Code Review command boundary is unavailable",)


@dataclass(frozen=True)
class _RunScope:
    status: str
    project: str | None
    workspace: str
    seal: str | None
    receipt: ResultReceipt | None
    public: bool


def _scope(
    root: Path,
    db: sqlite3.Connection,
    run: str,
    *,
    expected_project: str | None = None,
    local: bool = True,
) -> _RunScope:
    row = db.execute(
        """SELECT r.status,r.project_id,r.workspace,r.sha256,r.origin,r.current,
                  c.run_id IS NOT NULL,
                  r.workspace=? OR EXISTS (
                      SELECT 1 FROM history_bindings b WHERE b.run_id=r.run_id
                        AND b.source=r.workspace AND b.target=?)
           FROM runs r LEFT JOIN closed_runs c USING(run_id) WHERE r.run_id=?""",
        (str(root.resolve()), str(root.resolve()), run),
    ).fetchone()
    if row is None:
        raise MissingObservationSource("Unknown workflow run")
    status, project, workspace, seal, origin, current, public, bound = row
    if expected_project is not None and project != expected_project:
        raise MissingObservationSource("Unknown run in the authorized project")
    receipt = None
    if public:
        if local and not bound:
            raise MissingObservationSource("Unknown run in the authorized workspace")
        if origin == "managed":
            receipt = operational_receipt(db, run, project)
    elif local:
        active = current and status == "active" and seal is None and bound
        if not active:
            store = project_store(root)
            binding = source_binding(root) if store is None else None
            private = (store is not None and store.run_id == run) or (
                binding is not None and binding.run_id == run and binding.profile_id == project
            )
            if not private or origin != "managed":
                raise MissingObservationSource("Unknown workflow run")
    else:
        raise MissingObservationSource("Accepted workflow history is unavailable")
    if seal is not None:
        graph_state.verify_seal(db, run, seal)
    return _RunScope(status, project, workspace, seal, receipt, bool(public))


def _run(
    root: Path,
    db: sqlite3.Connection,
    run: str,
    at: str | None,
    scope: _RunScope,
    *,
    local: bool = False,
    usage_only: bool = False,
) -> RunObservation:
    status, project, workspace = scope.status, scope.project, scope.workspace
    events: list[LedgerEvent] = graph_records.read(db, run, domain="run", name="events")[
        "run", "events"
    ]
    published = {
        "created",
        "reserved",
        "verification_started",
        "finished",
        "reconciled",
        "archived",
        "retry",
        "revised",
        "accepted",
        "correction_decided",
    }
    corrections: list[CorrectionRecord] = graph_records.read(
        db, run, domain="run", name="corrections"
    ).get(("run", "corrections"), [])
    decisions = iter(corrections)
    usage_events = []
    published_events = []
    tasks = dict(db.execute("SELECT node_id,task FROM graph_steps WHERE run_id=?", (run,)))
    for entry in events:
        kind = entry["event"]
        if kind not in published and kind not in {
            "pilot_answer_accepted",
            "approval_resumed",
            "managed_review_usage",
            "pilot_worker_stopped",
        }:
            continue
        decision: Mapping[str, object] = next(decisions, {}) if kind == "correction_decided" else {}
        node = entry.get("node")
        retry = entry.get("test_retry")
        repair_node = retry["repair_node"] if retry else None
        if (
            decision.get("kind") == "quality" and entry.get("decision") in {"retry", "escalate"}
        ) or (kind == "retry" and entry.get("stage") in {"static", "tests", "docs", "review"}):
            repair_node = node
        event = RunEvent(
            kind,
            entry["at"],
            node,
            entry.get("dispatch_id"),
            entry.get("outcome"),
            entry.get("status"),
            entry.get("role"),
            entry.get("harness"),
            entry.get("stage"),
            entry.get("decision"),
            entry.get("target"),
            entry.get("task") or tasks.get(node or ""),
            repair_node,
        )
        usage_events.append(event)
        if local or kind in published:
            published_events.append(event if local else event._replace(task=entry.get("task")))
    eligible_search = "" if local else "AND f.eligible=1"
    applications = (
        ()
        if usage_only
        else db.execute(
            f"""SELECT DISTINCT dispatch_id,lesson_id,revision,report_outcome,search_id,f.event_id
           FROM lesson_applications LEFT JOIN telemetry_feed f ON f.kind='search'
           AND f.ref=CAST(search_id AS TEXT) {eligible_search} WHERE run_id=? ORDER BY dispatch_id,lesson_id,revision""",
            (run,),
        )
    )
    checks: dict[str, ExecutionReceipt] = graph_records.read(
        db, run, domain="run", name="executions"
    ).get(("run", "executions"), {})
    # Existing offsets count spans in the order of the original usage archive.
    name = f".factory/memory/history/{run}/usage.acpx.json"
    closed = scope.seal is not None
    blob = _artifact_checksum(db, run, name, "usage", None, closed=closed)
    usage = ArchiveUsage.model_validate_json(artifacts.read(db, run, name, blob)) if blob else None
    if usage is None and local and any(event.get("managed_acpx_usage") for event in events):
        state = parse_state(graph_state.read(db, run))
        if state.get("managed_intake_sha256") or state.get("pilot_bundle_sha256"):
            usage = ArchiveUsage.model_validate(collect(state))
    if usage is not None:
        require(
            usage.run_id == run and usage.project_id == project,
            "Usage archive belongs to another run or project",
        )
    review_checks, gaps = _archived_review_checks(root, db, run, events, scope.receipt)
    receipt_gaps = tuple(gap.reason for gap in scope.receipt.missing) if scope.receipt else ()
    native = native_usage(events)
    sessions = usage.sessions if usage else []
    return RunObservation(
        run,
        project,
        status,
        at,
        published_events,
        [
            Correction(
                c["node_id"],
                c["decision"],
                c["from_profile"],
                c["to_profile"],
                c["cause"],
                *c["identity"][1:],
            )
            for c in corrections
            if c.get("cause") in {"static", "tests", "docs", "review"}
            and isinstance(c.get("from_profile"), str)
            and len(c.get("identity", [])) == 4
        ],
        {
            row[0]
            for row in db.execute(
                "SELECT dispatch_id FROM graph_attempts WHERE run_id=? AND dispatch_id IS NOT NULL",
                (run,),
            )
        },
        [
            LessonApplication(
                dispatch,
                lesson,
                revision,
                outcome,
                search,
                uid or (f"search:{run}:{search}" if local and search is not None else None),
            )
            for dispatch, lesson, revision, outcome, search, uid in applications
        ],
        sessions,
        [] if usage_only else _transports(db, run, events, closed=closed),
        [
            CheckObservation(
                key,
                receipt["dispatch_id"],
                receipt["node_id"],
                receipt["spec"]["id"],
                receipt["started_at"],
                receipt.get("ended_at"),
                receipt["status"],
                receipt["result"].get("exit_code") if "result" in receipt else None,
            )
            for key, receipt in sorted(checks.items())
            if "composite_parent" not in receipt
        ],
        {} if usage_only else _report_references(db, run, closed=closed),
        usage.native if usage else archived_receipts(native),
        usage_evidence=RunUsageEvidence(
            usage_events,
            review_usage_sessions(sessions, events, workspace),
            native,
            review_checks,
            gaps + receipt_gaps,
        ),
    )


def _artifact_checksum(
    db: sqlite3.Connection, run: str, path: str, kind: str, dispatch: str | None, *, closed: bool
) -> str | None:
    live = db.execute(
        """SELECT kind,node_id,dispatch_id,sha256,document_id FROM artifacts
           WHERE run_id=? AND path=?""",
        (run, path),
    ).fetchone()
    if closed:
        sealed = db.execute(
            """SELECT kind,node_id,dispatch_id,sha256,document_id FROM sealed_artifacts
               WHERE run_id=? AND path=?""",
            (run, path),
        ).fetchone()
        require(sealed == live, "Observation evidence differs from the accepted inventory")
    if live is None:
        return None
    stored_kind, _, stored_dispatch, checksum, _ = live
    require(
        (stored_kind, stored_dispatch) == (kind, dispatch),
        "Observation evidence has unexpected ownership",
    )
    assert isinstance(checksum, str)
    return checksum


def _report_references(
    db: sqlite3.Connection, run: str, *, closed: bool
) -> dict[str, ReportReference]:
    if closed:
        rows = db.execute(
            """SELECT s.dispatch_id,s.path,s.sha256,a.artifact_id IS NOT NULL
               FROM sealed_artifacts s LEFT JOIN artifacts a ON a.run_id=s.run_id AND a.path=s.path
                  AND (a.sha256,a.kind,a.node_id,a.dispatch_id,a.document_id)
                      IS (s.sha256,s.kind,s.node_id,s.dispatch_id,s.document_id)
               WHERE s.run_id=? AND s.kind='report'""",
            (run,),
        )
    else:
        rows = db.execute(
            "SELECT dispatch_id,path,sha256,1 FROM artifacts WHERE run_id=? AND kind='report'",
            (run,),
        )
    reports = {}
    for dispatch, path, checksum, bound in rows:
        require(bound, "Report reference differs from the accepted inventory")
        reports[dispatch] = ReportReference(dispatch, path, checksum)
    return reports


def _project_id(db: sqlite3.Connection, run: str | None) -> str | None:
    row = db.execute(
        "SELECT project_id FROM runs WHERE run_id=?",
        (run,),
    ).fetchone()
    return row[0] if row else None


def _process_state(
    db: sqlite3.Connection, run: str, *, require_closed: bool
) -> tuple[str, ProcessState, str | None]:
    row = db.execute(
        """SELECT process,state_id,subject_id FROM process_runs WHERE run_id=?
           AND process IN ('meta-retro','self-improvement') AND (closed=1 OR NOT ?)""",
        (run, require_closed),
    ).fetchone()
    if row is None:
        raise MissingObservationSource("Unknown workflow or Retro process run")
    process, state_id, subject_id = row
    state = ProcessState.model_validate(graph_documents.read(db, "process-state", state_id))
    subject = graph_documents.read(db, "process-subject", subject_id)
    project = subject.get("project") if isinstance(subject, dict) else None
    return process, state, project if isinstance(project, str) else None


def _process_source(
    run: str, at: str | None, process: str, state: ProcessState, project: str | None
) -> ProcessUsageObservation:
    return ProcessUsageObservation(
        run,
        process,
        project,
        at,
        list(state.usage()),
        state.terminal or "active",
        state.usage_roles(),
    )


def _process_usage(
    db: sqlite3.Connection, run: str, at: str | None, *, require_closed: bool
) -> ProcessUsageObservation:
    return _process_source(run, at, *_process_state(db, run, require_closed=require_closed))


def _child_run(kind: str, state: ProcessState) -> str | None:
    child = state.facts.get("child") if kind == "self-improvement" else None
    run = child.get("run_id") if isinstance(child, dict) else None
    return run if isinstance(run, str) else None


def _observation(
    root: Path, db: sqlite3.Connection, kind: str, ref: str, uid: str, at: str
) -> ObservationSource:
    if kind == "run":
        return _run(root, db, ref, at, _scope(root, db, ref, local=False))
    if kind == "process_usage":
        return _process_usage(db, ref, at, require_closed=True)
    if kind == "search":
        row = db.execute(
            f"SELECT {','.join(SEARCH_FIELDS)} FROM lesson_searches WHERE id=?",
            (ref,),
        ).fetchone()
        if row is None:
            raise MissingObservationSource("Unknown lesson search")
        search = SearchRow.model_validate({**dict(row), "matches": read_hits(db, row["id"])})
        return SearchObservation(uid, at, _project_id(db, search.run_id), search)
    if kind == "teacher":
        row = db.execute("SELECT created_at FROM teacher_jobs WHERE id=?", (ref,)).fetchone()
        if row is None:
            raise MissingObservationSource("Unknown Teacher event")
        (created,) = row
        job = load_job(db, ref)
        project = _project_id(db, job.incident) if job.kind == "accept" else None
        return TeacherObservation(uid, at, project, ref, created, job)
    raise ValueError("Unknown telemetry feed kind")


@contextmanager
def _snapshot(root: Path) -> Iterator[sqlite3.Connection]:
    path = workflow_db.database_path(root)
    if not path.is_file():
        raise FileNotFoundError("Workflow database not found")
    try:
        preflight_recovery(path, SCHEMA, "workflow database", 5)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            check_layout(db, SCHEMA, "workflow database")
            yield db
    except sqlite3.Error as exc:
        raise ValueError("Could not read workflow observations") from exc


def read_run(
    root: Path, run: str, *, expected_project: str | None = None
) -> list[ObservationSource]:
    """Read the domain records in one snapshot, independently of the delivery queue."""
    with _snapshot(root) as db:
        return _read_snapshot(root, db, run, expected_project=expected_project)


def _read_snapshot(
    root: Path, db: sqlite3.Connection, run: str, *, expected_project: str | None
) -> list[ObservationSource]:
    if db.execute("SELECT 1 FROM runs WHERE run_id=?", (run,)).fetchone() is None:
        closed = db.execute(
            "SELECT at FROM telemetry_feed WHERE kind='process_usage' AND ref=?", (run,)
        ).fetchone()
        kind, state, project = _process_state(db, run, require_closed=False)
        if expected_project is not None and project != expected_project:
            raise MissingObservationSource("Unknown process in the authorized project")
        process = _process_source(run, closed[0] if closed else None, kind, state, project)
        if project is None or (child := _child_run(kind, state)) is None:
            return [process]
        try:
            scope = _scope(root, db, child, expected_project=project)
        except MissingObservationSource:
            return [process]
        return [process, *_workflow_records(root, db, child, scope)]
    scope = _scope(root, db, run, expected_project=expected_project)
    return _workflow_records(root, db, run, scope)


def _workflow_records(
    root: Path, db: sqlite3.Connection, run: str, scope: _RunScope
) -> list[ObservationSource]:
    closed = db.execute(
        "SELECT at FROM telemetry_feed WHERE kind='run' AND ref=?", (run,)
    ).fetchone()
    source = _run(root, db, run, closed[0] if closed else None, scope, local=True)
    records: list[ObservationSource] = [source]
    search_fields = ",".join(f"s.{field}" for field in SEARCH_FIELDS)
    for row in db.execute(
        f"""SELECT {search_fields},f.event_id FROM lesson_searches s LEFT JOIN telemetry_feed f
           ON f.kind='search' AND f.ref=CAST(s.id AS TEXT) WHERE s.run_id=? ORDER BY s.id""",
        (run,),
    ):
        data = dict(row)
        uid = data.pop("event_id") or f"search:{run}:{row['id']}"
        records.append(
            SearchObservation(
                uid,
                row["at"],
                source.project,
                SearchRow.model_validate({**data, "matches": read_hits(db, row["id"])}),
            )
        )
    records.extend(_teachers(db, run, scope))
    return records


def _teachers(db: sqlite3.Connection, run: str, scope: _RunScope) -> Iterator[TeacherObservation]:
    if not scope.public:
        return
    field = "final_teacher_event"
    key = graph_records.read(db, run, domain="run", name=field).get(("run", field))
    if key is None:
        return
    row = db.execute(
        """SELECT created_at,updated_at FROM teacher_jobs WHERE id=? AND kind='accept' AND incident=?""",
        (key, run),
    ).fetchone()
    require(row is not None, "Current progress for the archived Teacher assignment is missing")
    assert row is not None
    created, updated = row
    yield TeacherObservation(
        "teacher:" + key, updated, scope.project, key, created, load_job(db, key)
    )


def _waits(db: sqlite3.Connection, run: str, scope: _RunScope) -> dict[str, RunWaitObservation]:
    if scope.receipt is not None:
        evidence = scope.receipt.waits
    elif scope.seal is None:
        owner = _find(db, run)
        if owner is None or owner.profile_id != scope.project or owner.result_id is not None:
            return {}
        workers = read_worker_waits(db, run)
        for dispatch, spans in owner.provider_waits.items():
            workers[dispatch] = (*workers.get(dispatch, ()), *spans)
        evidence = ReceiptWaits(
            run_intervals=tuple(span for span in owner.waits if span.reason != "provider"),
            worker_intervals_by_dispatch=workers,
        )
    else:
        return {}
    return {
        run: RunWaitObservation(
            wait_totals(evidence.run_intervals),
            {
                dispatch: wait_totals(spans)
                for dispatch, spans in evidence.worker_intervals_by_dispatch.items()
            },
        )
    }


def read_epic(root: Path, run: str, *, expected_project: str) -> EpicObservation:
    """Resolve a requested local scope before reading any of its measured work."""
    with _snapshot(root) as db:
        if db.execute("SELECT 1 FROM runs WHERE run_id=?", (run,)).fetchone() is not None:
            scope = _scope(root, db, run, expected_project=expected_project)
            source = _run(root, db, run, None, scope, local=True, usage_only=True)
            return EpicObservation(
                run,
                scope.project,
                (source,),
                tuple(_teachers(db, run, scope)),
                waits=_waits(db, run, scope),
            )
        kind, state, project = _process_state(db, run, require_closed=False)
        if project != expected_project:
            raise LookupError("Unknown process in the authorized project")
        parent = _process_source(run, None, kind, state, project)
        child_id = _child_run(kind, state)
        if child_id is None:
            return EpicObservation(run, project, (), process=parent)
        try:
            scope = _scope(root, db, child_id, expected_project=project)
        except MissingObservationSource:
            return EpicObservation(
                run,
                project,
                (),
                gaps=("Linked Implement unavailable in the authorized project",),
                process=parent,
            )
        source = _run(root, db, child_id, None, scope, local=True, usage_only=True)
        return EpicObservation(
            run,
            project,
            (source,),
            tuple(_teachers(db, child_id, scope)),
            process=parent,
            waits=_waits(db, child_id, scope),
        )


def next_event(root: Path, after: int, until: int) -> ExportEvent | None:
    with _snapshot(root) as db:
        row = db.execute(
            f"SELECT * FROM telemetry_feed f WHERE {_ELIGIBLE} AND seq>? AND seq<=? ORDER BY seq LIMIT 1",
            (after, until),
        ).fetchone()
        if row is None:
            return None
        return ExportEvent(
            row["seq"],
            row["event_id"],
            _observation(root, db, row["kind"], row["ref"], row["event_id"], row["at"]),
        )


def save_cursor(root: Path, key: str, cursor: TraceCursor) -> None:
    with workflow_db.database(root) as db:
        db.execute(
            """INSERT INTO telemetry_offsets(receiver,seq,span_offset,pending_digest)
            VALUES (?,?,?,?) ON CONFLICT(receiver) DO UPDATE SET seq=excluded.seq,
            span_offset=excluded.span_offset,pending_digest=excluded.pending_digest""",
            (key, *cursor),
        )
