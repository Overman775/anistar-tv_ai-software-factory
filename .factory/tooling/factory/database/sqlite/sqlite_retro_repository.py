"""Transactional SQLite registry in the persistent controller workspace."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unicodedata import normalize
from uuid import uuid4

from pydantic import BaseModel

from factory.database.sqlite.adapter import checked_sqlite_file, storage_file
from factory.database.sqlite.layout import check_layout, preflight_recovery, read_snapshot
from factory.database.sqlite.retro_schema import DATABASE, NAME, SCHEMA
from factory.runtime.knowledge.lesson_index import fts_query, search_terms
from factory.runtime.retro.models import (
    Attempt,
    AttemptUpdate,
    Decision,
    Finding,
    FindingDecision,
    FindingHistory,
    FindingMatch,
    FindingStatus,
    Observation,
    ObservationEffect,
    ObservationReceipt,
    Presence,
    RetroAssignment,
    RetroError,
    RetroObservation,
    RetroReceipt,
    RetroReport,
    VersionEvidence,
)
from factory.runtime.workflow_core import digest

TIMEOUT = 5
SQLITE_INTEGER_MAX = 2**63 - 1


def _database_path(root: Path) -> Path:
    return checked_sqlite_file(storage_file(root, DATABASE))


def _exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


@contextmanager
def _schema_errors() -> Iterator[None]:
    try:
        yield
    except sqlite3.DatabaseError as exc:
        if str(exc) == f"Unsupported {NAME}":
            raise RetroError("database_schema", "Unsupported retro registry layout") from exc
        raise


def _layout(db: sqlite3.Connection, *, initialize: bool = False) -> None:
    with _schema_errors():
        check_layout(db, SCHEMA, NAME, initialize=initialize)


def _read[T](root: Path, operation: Callable[[sqlite3.Connection], T], empty: T) -> T:
    path = _database_path(root)
    if not _exists(path):
        return empty

    def inspect(db: sqlite3.Connection) -> T:
        _layout(db)
        db.row_factory = sqlite3.Row
        return operation(db)

    return read_snapshot(path, inspect, TIMEOUT)


@contextmanager
def _write(root: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    path = _database_path(root)
    if initialize:
        path.parent.mkdir(parents=True, exist_ok=True)
    with _schema_errors():
        preflight_recovery(path, SCHEMA, NAME, TIMEOUT)
    mode = "rwc" if initialize else "rw"
    with (
        closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=TIMEOUT)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if initialize:
            # A rejected first import still leaves a readable, empty registry.
            _layout(db, initialize=True)
            db.commit()
        db.execute("BEGIN IMMEDIATE")
        _layout(db)
        yield db


def _json(record: BaseModel, *, exclude: set[str] | None = None) -> str:
    return json.dumps(
        record.model_dump(mode="json", exclude=exclude),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _time() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def register_assignment(root: Path, assignment: RetroAssignment) -> None:
    """Register a coordinator-issued write scope. Analysis-only issues no write capability."""
    if assignment.mode == "analysis-only":
        return
    document = _json(assignment)
    with _write(root, initialize=True) as db:
        row = db.execute(
            "SELECT document FROM retro_assignments WHERE dispatch=?", (assignment.dispatch,)
        ).fetchone()
        if row is None:
            db.execute(
                "INSERT INTO retro_assignments(dispatch,document) VALUES (?,?)",
                (assignment.dispatch, document),
            )
        elif row["document"] != document:
            raise RetroError("retro_conflict", "Dispatch already has a different registry scope")


def revoke_assignment(root: Path, dispatch: str) -> None:
    if not _exists(_database_path(root)):
        return
    with _write(root) as db:
        db.execute("UPDATE retro_assignments SET active=0 WHERE dispatch=?", (dispatch,))


def _assignment(db: sqlite3.Connection, dispatch: str, variant: str) -> RetroAssignment:
    row = db.execute(
        """SELECT document FROM retro_assignments WHERE dispatch=? AND
           (active=1 OR EXISTS (SELECT 1 FROM retro_receipts WHERE variant=? AND dispatch=?))""",
        (dispatch, variant, dispatch),
    ).fetchone()
    if row is not None:
        assignment = RetroAssignment.model_validate_json(row["document"])
        if assignment.variant == variant:
            return assignment
    raise RetroError("retro_assignment", "Dispatch has no registry write scope for this variant")


def submit(root: Path, dispatch: str, report: RetroReport, *, variant: str) -> RetroReceipt:
    if report.mode != "record":
        raise RetroError("retro_read_only", "Analysis-only reports cannot be submitted")
    if (
        report.dispatch != dispatch
        or report.variant != variant
        or not _exists(_database_path(root))
    ):
        raise RetroError(
            "retro_assignment", "Report must match a registered registry write assignment"
        )
    with _write(root) as db:
        assignment = _assignment(db, dispatch, variant)
        versions = assignment.validate_report(report)
        return _save_report(db, report, versions)


def import_report(root: Path, assignment: RetroAssignment, report: RetroReport) -> RetroReceipt:
    """Accept original report episodes within a trusted current coordinator's scope."""
    if assignment.mode != "record":
        raise RetroError("retro_read_only", "Analysis-only assignments cannot import reports")
    versions = assignment.validate_report(report, imported=True)
    with _write(root, initialize=True) as db:
        return _save_report(db, report, versions)


def _save_report(
    db: sqlite3.Connection, report: RetroReport, versions: tuple[VersionEvidence | None, ...]
) -> RetroReceipt:
    content = digest(_json(report).encode())
    key = report.variant, report.dispatch
    previous = db.execute(
        "SELECT content_sha256,document FROM retro_receipts WHERE variant=? AND dispatch=?", key
    ).fetchone()
    if previous is not None:
        if previous["content_sha256"] != content:
            raise RetroError(
                "retro_conflict", "This report dispatch already has a different package"
            )
        return RetroReceipt.model_validate_json(previous["document"])
    initial_findings: dict[str, Finding] = {}
    groups: dict[str, tuple[str, bool]] = {}
    observations = tuple(
        _save_observation(db, report.variant, item, version, initial_findings, groups)
        for item, version in zip(report.observations, versions, strict=True)
    )
    result = RetroReceipt(
        dispatch=report.dispatch, variant=report.variant, observations=observations
    )
    db.execute("INSERT INTO retro_receipts VALUES (?,?,?,?)", (*key, content, _json(result)))
    return result


def _finding(db: sqlite3.Connection, variant: str, finding_id: str) -> Finding | None:
    row = db.execute(
        "SELECT * FROM retro_findings WHERE variant=? AND finding_id=?", (variant, finding_id)
    ).fetchone()
    return Finding.model_validate(dict(row)) if row is not None else None


def _require_finding(db: sqlite3.Connection, variant: str, finding_id: str) -> Finding:
    finding = _finding(db, variant, finding_id)
    if finding is None:
        raise RetroError("retro_not_found", "Finding does not exist in the selected variant")
    return finding


def _check_revision(finding: Finding, revision: int | None) -> None:
    if finding.revision != revision:
        raise RetroError(
            "retro_revision_conflict",
            f"Read finding {finding.finding_id} at revision {finding.revision} before resubmitting",
            finding_id=finding.finding_id,
            revision=finding.revision,
        )


def _index(db: sqlite3.Connection, finding: Finding) -> None:
    terms = (finding.operation, finding.condition, finding.symptom)
    db.execute(
        "INSERT INTO retro_terms VALUES (?,?,?,?)",
        (finding.finding_id, *(normalize("NFC", term) for term in terms)),
    )


def _new_finding(db: sqlite3.Connection, variant: str, item: RetroObservation, at: str) -> Finding:
    for candidate in item.candidate_ids:
        match = _require_finding(db, variant, candidate)
        if match.process != item.process:
            raise RetroError("retro_scope", "Candidate belongs to a different process")
    finding = Finding(
        finding_id=f"finding-{uuid4().hex}",
        variant=variant,
        process=item.process,
        operation=item.operation,
        condition=item.condition,
        symptom=item.symptom,
        status="open" if item.outcome == "failure" and not item.candidate_ids else "unconfirmed",
        revision=1,
        last_observed=at,
    )
    row = finding.model_dump()
    db.execute(
        """INSERT INTO retro_findings VALUES
           (:finding_id,:variant,:process,:operation,:condition,:symptom,:status,:revision,
            :last_observed,:decision)""",
        row,
    )
    _index(db, finding)
    return finding


def _latest_checked_attempt(db: sqlite3.Connection, finding_id: str) -> Attempt | None:
    row = db.execute(
        """SELECT document FROM retro_attempts WHERE finding_id=?
           AND status NOT IN ('active','failed') ORDER BY rowid DESC LIMIT 1""",
        (finding_id,),
    ).fetchone()
    return Attempt.model_validate_json(row["document"]) if row is not None else None


def _advance_finding(
    db: sqlite3.Connection,
    finding: Finding,
    *,
    status: FindingStatus,
    observed_at: str | None = None,
    decision: Decision | None = None,
) -> Finding:
    updated = finding.model_copy(
        update={
            "status": status,
            "revision": finding.revision + 1,
            "last_observed": observed_at or finding.last_observed,
            "decision": decision,
        }
    )
    db.execute(
        "UPDATE retro_findings SET status=?,revision=?,last_observed=?,decision=? WHERE finding_id=?",
        (
            updated.status,
            updated.revision,
            updated.last_observed,
            updated.decision,
            updated.finding_id,
        ),
    )
    return updated


def _known_episode(
    db: sqlite3.Connection, variant: str, source_id: str, episode: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(
        """SELECT content_sha256,document FROM retro_observations
           WHERE variant=? AND source_id=? AND episode=?""",
        (variant, source_id, episode),
    ).fetchone()
    return row


def _record_observation(
    db: sqlite3.Connection,
    variant: str,
    item: RetroObservation,
    version: VersionEvidence | None,
    at: str,
    initial_findings: dict[str, Finding],
    grouped_finding: str | None,
) -> Observation:
    if grouped_finding is not None:
        finding = _require_finding(db, variant, grouped_finding)
        if (finding.process, finding.operation) != (item.process, item.operation):
            raise RetroError(
                "retro_scope", "Grouped episodes must concern the same process and operation"
            )
        attempt = None
    elif item.finding_id is None:
        finding = _new_finding(db, variant, item, at)
        attempt = None
    else:
        finding = _require_finding(db, variant, item.finding_id)
        if finding.process != item.process:
            raise RetroError("retro_scope", "Finding belongs to a different process")
        _check_revision(
            initial_findings.setdefault(finding.finding_id, finding), item.expected_revision
        )
        attempt = _latest_checked_attempt(db, finding.finding_id)

    observation_id = f"obs-{uuid4().hex}"
    presence: Presence = "unknown"
    effect: ObservationEffect = "unknown"
    status = finding.status
    if attempt is not None:
        updated, presence, effect = attempt.observe(
            item, version, observation_id, same_operation=item.operation == finding.operation
        )
        if updated is not attempt:
            _save_attempt(db, updated)
        if effect != "unknown":
            status = effect
        elif attempt.status != updated.status and updated.status == "deployed":
            status = "awaiting-check"
    if item.finding_id is not None or grouped_finding is not None:
        finding = _advance_finding(
            db,
            finding,
            status=status,
            observed_at=at,
            decision=finding.decision if effect == "unknown" else None,
        )

    receipt = ObservationReceipt(
        source_id=item.source_id,
        episode=item.episode,
        finding_id=finding.finding_id,
        observation_id=observation_id,
        revision=finding.revision,
    )
    return Observation(
        receipt=receipt,
        report=item,
        observed_at=at,
        version=version,
        presence=presence,
        effect=effect,
        attempt_id=attempt.attempt_id if attempt else None,
    )


def _save_observation(
    db: sqlite3.Connection,
    variant: str,
    item: RetroObservation,
    version: VersionEvidence | None,
    initial_findings: dict[str, Finding],
    groups: dict[str, tuple[str, bool]],
) -> ObservationReceipt:
    previous = _known_episode(db, variant, item.source_id, item.episode)
    identity = (
        _json(item, exclude={"expected_revision", "new_group"})
        + "|"
        + (_json(version) if version else "")
    )
    content = digest(identity.encode())
    if previous is not None:
        if previous["content_sha256"] != content:
            raise RetroError(
                "retro_conflict", "This source episode already has a different observation"
            )
        receipt = Observation.model_validate_json(previous["document"]).receipt
        if item.new_group is not None:
            replay = receipt.finding_id, True
            if groups.setdefault(item.new_group, replay) != replay:
                raise RetroError(
                    "retro_conflict", "Report-local group conflicts with recorded findings"
                )
        return receipt
    group = groups.get(item.new_group) if item.new_group is not None else None
    if group is not None and group[1]:
        raise RetroError(
            "retro_revision_conflict", "Read the existing finding before attaching a new episode"
        )
    observation = _record_observation(
        db, variant, item, version, _time(), initial_findings, group[0] if group else None
    )
    if item.new_group is not None:
        groups[item.new_group] = observation.receipt.finding_id, False
    db.execute(
        "INSERT INTO retro_observations VALUES (?,?,?,?,?,?,?)",
        (
            observation.receipt.observation_id,
            variant,
            item.source_id,
            item.episode,
            content,
            observation.receipt.finding_id,
            _json(observation),
        ),
    )
    return observation.receipt


def receipt(root: Path, variant: str, dispatch: str) -> RetroReceipt | None:
    def query(db: sqlite3.Connection) -> RetroReceipt | None:
        row = db.execute(
            "SELECT document FROM retro_receipts WHERE variant=? AND dispatch=?",
            (variant, dispatch),
        ).fetchone()
        return RetroReceipt.model_validate_json(row["document"]) if row is not None else None

    return _read(root, query, None)


def find_episode(
    root: Path, variant: str, source_id: str, episode: str
) -> ObservationReceipt | None:
    def query(db: sqlite3.Connection) -> ObservationReceipt | None:
        row = _known_episode(db, variant, source_id, episode)
        return Observation.model_validate_json(row["document"]).receipt if row is not None else None

    return _read(root, query, None)


def _pagination(limit: int, offset: int = 0) -> None:
    if not 1 <= limit <= 200 or not 0 <= offset <= SQLITE_INTEGER_MAX:
        raise RetroError(
            "retro_arguments",
            f"Use a limit between 1 and 200 and an offset between 0 and {SQLITE_INTEGER_MAX}",
        )


def closed_pr_attempts(root: Path, variant: str) -> tuple[Attempt, ...]:
    def query(db: sqlite3.Connection) -> tuple[Attempt, ...]:
        rows = db.execute(
            """SELECT a.document FROM retro_findings f JOIN retro_attempts a USING(finding_id)
               WHERE f.variant=? AND 'closed-unmerged'=(
                   SELECT u.value->>'status' FROM json_each(a.document,'$.updates') u
                   WHERE u.value->>'status' IN ('pr-open','closed-unmerged','merged')
                   ORDER BY CAST(u.key AS INTEGER) DESC LIMIT 1
               ) ORDER BY a.rowid""",
            (variant,),
        )
        return tuple(Attempt.model_validate_json(row[0]) for row in rows)

    return _read(root, query, ())


def list_findings(
    root: Path,
    variant: str,
    *,
    process: str | None = None,
    status: FindingStatus | None = None,
    decision: Decision | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[Finding, ...]:
    _pagination(limit, offset)

    def query(db: sqlite3.Connection) -> tuple[Finding, ...]:
        rows = db.execute(
            """SELECT * FROM retro_findings WHERE variant=? AND (? IS NULL OR process=?)
               AND (? IS NULL OR status=?) AND (? IS NULL OR decision=?)
               ORDER BY last_observed DESC,finding_id LIMIT ? OFFSET ?""",
            (variant, process, process, status, status, decision, decision, limit, offset),
        )
        return tuple(Finding.model_validate(dict(row)) for row in rows)

    return _read(root, query, ())


def search(
    root: Path, variant: str, query: str, *, process: str | None = None, limit: int = 3
) -> tuple[FindingMatch, ...]:
    _pagination(limit)
    match = fts_query(search_terms(query))

    def search_index(db: sqlite3.Connection) -> tuple[FindingMatch, ...]:
        if not match:
            return ()
        rows = db.execute(
            """SELECT f.*,snippet(retro_terms,-1,'','',' … ',24) AS snippet
               FROM retro_terms JOIN retro_findings f USING (finding_id)
               WHERE retro_terms MATCH ? AND variant=? AND (? IS NULL OR process=?)
               ORDER BY bm25(retro_terms),f.finding_id LIMIT ?""",
            (match, variant, process, process, limit),
        )
        found = []
        for row in rows:
            values = dict(row)
            excerpt = values.pop("snippet")
            found.append(
                FindingMatch(finding=Finding.model_validate(values), snippet=excerpt[:600])
            )
        return tuple(found)

    return _read(root, search_index, ())


def show(root: Path, variant: str, finding_id: str) -> FindingHistory | None:
    def query(db: sqlite3.Connection) -> FindingHistory | None:
        finding = _finding(db, variant, finding_id)
        if finding is None:
            return None
        return FindingHistory(
            finding=finding,
            observations=_documents(db, "retro_observations", finding_id, Observation),
            attempts=_documents(db, "retro_attempts", finding_id, Attempt),
            decisions=_documents(db, "retro_decisions", finding_id, FindingDecision),
        )

    return _read(root, query, None)


def _documents[T: BaseModel](
    db: sqlite3.Connection, table: str, finding_id: str, record_type: type[T]
) -> tuple[T, ...]:
    rows = db.execute(
        f"SELECT document FROM {table} WHERE finding_id=? ORDER BY rowid", (finding_id,)
    )
    return tuple(record_type.model_validate_json(row["document"]) for row in rows)


def rebuild_index(root: Path, variant: str) -> int:
    if not _exists(_database_path(root)):
        return 0
    with _write(root) as db:
        db.execute(
            """DELETE FROM retro_terms WHERE finding_id IN
               (SELECT finding_id FROM retro_findings WHERE variant=?)""",
            (variant,),
        )
        count = 0
        for row in db.execute("SELECT * FROM retro_findings WHERE variant=?", (variant,)):
            _index(db, Finding.model_validate(dict(row)))
            count += 1
        return count


def _save_attempt(db: sqlite3.Connection, attempt: Attempt) -> None:
    db.execute(
        """INSERT INTO retro_attempts VALUES (?,?,?,?) ON CONFLICT(attempt_id)
           DO UPDATE SET status=excluded.status,document=excluded.document""",
        (attempt.attempt_id, attempt.finding_id, attempt.status, _json(attempt)),
    )


def _can_start_attempt(db: sqlite3.Connection, finding: Finding, run_id: str) -> bool:
    if finding.status in {"open", "reopened"}:
        return True
    if finding.status not in {"unconfirmed", "closed"} or finding.decision != "selected":
        return False
    latest = db.execute(
        "SELECT document FROM retro_decisions WHERE finding_id=? ORDER BY rowid DESC LIMIT 1",
        (finding.finding_id,),
    ).fetchone()
    if latest is None:
        return False
    choice = FindingDecision.model_validate_json(latest["document"])
    # Selection authorizes reproducing this episode. Effect still needs paired evidence.
    return (
        choice.run_id == run_id and choice.decision == "selected" and bool(choice.observation_ids)
    )


def reserve_attempt(root: Path, variant: str, finding_id: str, run_id: str) -> Attempt:
    if not _exists(_database_path(root)):
        raise RetroError("retro_not_found", "Registry has no findings")
    with _write(root) as db:
        finding = _require_finding(db, variant, finding_id)
        previous = db.execute(
            """SELECT a.document FROM retro_reservations r JOIN retro_attempts a USING(attempt_id)
               WHERE r.finding_id=? AND r.run_id=?""",
            (finding_id, run_id),
        ).fetchone()
        if previous is not None:
            return Attempt.model_validate_json(previous["document"])
        active = db.execute(
            "SELECT document FROM retro_attempts WHERE finding_id=? AND status='active'",
            (finding_id,),
        ).fetchone()
        if active is not None:
            attempt = Attempt.model_validate_json(active["document"])
        else:
            if not _can_start_attempt(db, finding, run_id):
                raise RetroError("retro_transition", "Finding is not ready for a new attempt")
            attempt = Attempt(
                attempt_id=f"attempt-{uuid4().hex}",
                finding_id=finding_id,
                run_id=run_id,
                status="active",
                started_at=_time(),
            )
            _save_attempt(db, attempt)
            _advance_finding(db, finding, status=finding.status, decision=finding.decision)
        db.execute(
            "INSERT INTO retro_reservations VALUES (?,?,?)",
            (finding_id, run_id, attempt.attempt_id),
        )
        return attempt


def update_attempt(
    root: Path, variant: str, finding_id: str, attempt_id: str, update: AttemptUpdate
) -> Attempt:
    if not _exists(_database_path(root)):
        raise RetroError("retro_not_found", "Registry has no findings")
    with _write(root) as db:
        finding = _require_finding(db, variant, finding_id)
        row = db.execute(
            "SELECT document FROM retro_attempts WHERE finding_id=? AND attempt_id=?",
            (finding_id, attempt_id),
        ).fetchone()
        if row is None:
            raise RetroError("retro_not_found", "Attempt does not belong to this finding")
        key = attempt_id, update.request_id
        content = digest(_json(update).encode())
        previous = db.execute(
            "SELECT content_sha256,result FROM retro_attempt_updates WHERE attempt_id=? AND request_id=?",
            key,
        ).fetchone()
        if previous is not None:
            if previous["content_sha256"] != content:
                raise RetroError(
                    "retro_conflict", "Attempt update was already recorded with different content"
                )
            return Attempt.model_validate_json(previous["result"])
        attempt = Attempt.model_validate_json(row["document"]).with_update(update)
        _save_attempt(db, attempt)
        statuses: dict[str, FindingStatus] = {
            "failed": finding.status,
            "verified": "prepared",
            "delivered": "prepared",
            "deployed": "awaiting-check",
            "pr-open": "prepared",
            "closed-unmerged": "closed",
            "merged": "prepared",
        }
        latest = db.execute(
            "SELECT attempt_id FROM retro_attempts WHERE finding_id=? ORDER BY rowid DESC LIMIT 1",
            (finding_id,),
        ).fetchone()
        keep_finding = latest[0] != attempt.attempt_id or (
            update.status in {"delivered", "pr-open", "closed-unmerged", "merged"}
            and attempt.status in {"deployed", "confirmed", "reopened"}
        )
        _advance_finding(
            db,
            finding,
            status=finding.status if keep_finding else statuses[update.status],
            decision=finding.decision if keep_finding else None,
        )
        db.execute(
            "INSERT INTO retro_attempt_updates VALUES (?,?,?,?)", (*key, content, _json(attempt))
        )
        return attempt


def record_decision(
    root: Path, variant: str, finding_id: str, revision: int, decision: FindingDecision
) -> Finding:
    return record_decisions(root, variant, [(finding_id, revision, decision)])[0]


def record_decisions(
    root: Path, variant: str, choices: list[tuple[str, int, FindingDecision]]
) -> list[Finding]:
    """Publish one selection atomically. A stale finding rolls back the entire ballot."""
    if not _exists(_database_path(root)):
        raise RetroError("retro_not_found", "Registry has no findings")
    with _write(root) as db:
        return [
            _decision(db, variant, finding_id, revision, choice)
            for finding_id, revision, choice in choices
        ]


def _decision(
    db: sqlite3.Connection, variant: str, finding_id: str, revision: int, decision: FindingDecision
) -> Finding:
    finding = _require_finding(db, variant, finding_id)
    key = finding_id, decision.request_id
    document = _json(decision)
    previous = db.execute(
        "SELECT document,result FROM retro_decisions WHERE finding_id=? AND request_id=?", key
    ).fetchone()
    if previous is not None:
        if previous["document"] != document:
            raise RetroError(
                "retro_conflict", "Decision was already recorded with different content"
            )
        return Finding.model_validate_json(previous["result"])
    _check_revision(finding, revision)
    if decision.related_finding_id:
        _require_finding(db, variant, decision.related_finding_id)
    status = finding.status
    if decision.decision == "reconsider" and status in {"closed", "unconfirmed"}:
        status = "open"
    result = _advance_finding(db, finding, status=status, decision=decision.decision)
    db.execute("INSERT INTO retro_decisions VALUES (?,?,?,?)", (*key, document, _json(result)))
    return result
