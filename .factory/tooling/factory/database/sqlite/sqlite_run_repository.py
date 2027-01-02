"""SQLite implementation of the workflow run repository."""

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import cast

from factory.contracts.runs import FACT_PAGE_LIMIT, ledger_fields
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_records,
    sqlite_history_repository,
    sqlite_teacher_job_repository,
    workflow_db,
)
from factory.database.sqlite.adapter import artifact_file, artifact_source_path
from factory.database.sqlite.layout import (
    layout_present,
    observation_snapshot,
    preflight_recovery,
    read_snapshot,
)
from factory.database.sqlite.sqlite_history_repository import cleanup_paths as cleanup_paths
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.history.artifact_ref import (
    ARTIFACT_PAGE_BYTES,
    ArtifactDeferred,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.run_repository import ArchiveReference, ObservationSlice
from factory.runtime.workflow_core import Invalid, digest, relative, require


def publish_input(root: Path, kind: str, value: object) -> str:
    with workflow_db.database(root) as db:
        return graph_documents.write(db, kind, value)


def read_input(root: Path, kind: str, key: str) -> object:
    with workflow_db.database(root) as db:
        db.execute("BEGIN")
        return graph_documents.read(db, kind, key)


def has_current(root: Path) -> bool:
    path = workflow_db.database_path(root)
    name = "workflow database"

    def inspect(db: sqlite3.Connection) -> bool:
        return (
            layout_present(db, SCHEMA, name)
            and db.execute("SELECT 1 FROM runs WHERE current=1").fetchone() is not None
        )

    try:
        preflight_recovery(path, SCHEMA, name, 5)
        return path.is_file() and read_snapshot(path, inspect, 5)
    except sqlite3.Error as exc:
        raise Invalid(f"Workflow database: {exc}") from exc


def worker_pool_available(root: Path, pool: str, profile_limit: int, dispatch: str) -> bool:
    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        return workflow_db.shared_pool_available(db, root, pool, profile_limit, dispatch)


def create_run(root: Path, state: State, evidence: Iterable[artifacts.Artifact]) -> None:
    workflow_db.save(root, state, create=True, evidence=evidence)


def save_progress(root: Path, state: State, evidence: Iterable[artifacts.Artifact]) -> None:
    workflow_db.save(root, state, evidence=evidence)


def store_artifact(
    root: Path,
    run: str,
    artifact: artifacts.Artifact,
    *,
    attachments: Iterable[artifacts.Artifact] = (),
) -> None:
    with workflow_db.database(root) as db:
        artifacts.put(db, run, artifact)
        for item in attachments:
            artifacts.put(db, run, item)


def artifact_head(root: Path, run: str) -> int:
    path = artifact_source_path(root, run)
    identity = artifact_file(path)
    if identity is None:
        return 0
    with workflow_db.read_only(), workflow_db.database(root) as db:
        head = artifacts.committed_head(db, run)
    require(artifact_file(artifact_source_path(root, run)) == identity, "Artifact source changed")
    return head


def _observation_event(db: sqlite3.Connection, record: int) -> LedgerEvent:
    """Inflate the public root fields without loading nested private evidence."""
    root = db.execute(
        "SELECT ordinal,parent,name,kind,value FROM graph_fields WHERE record_id=? AND ordinal=0",
        (record,),
    ).fetchone()
    require(root == (0, -1, "", "map", None), "Invalid Ledger event record root")
    kinds = db.execute(
        """SELECT kind,value FROM graph_fields
           WHERE record_id=? AND name='event' AND parent=0 LIMIT 2""",
        (record,),
    ).fetchall()
    require(
        len(kinds) == 1 and kinds[0][0] == "str" and type(kinds[0][1]) is str,
        "Invalid Ledger event kind",
    )
    names = tuple(sorted(ledger_fields(kinds[0][1]) | {"event"}))
    placeholders = ",".join("?" for _ in names)
    rows = db.execute(
        f"""SELECT name,kind,value FROM graph_fields
            WHERE record_id=? AND parent=0 AND name IN ({placeholders})
            ORDER BY ordinal LIMIT ?""",
        (record, *names, 1 + len(names)),
    )
    fields: list[graph_records.Field] = [root]
    fields.extend(
        (index, 0, field, tag, value) for index, (field, tag, value) in enumerate(rows, start=1)
    )
    return cast(LedgerEvent, graph_records.inflate(fields))


def observation_slice(root: Path, run: str, start: int, limit: int) -> ObservationSlice | None:
    require(type(start) is int and 0 <= start <= 2**63 - 1, "Invalid Ledger fact start")
    require(type(limit) is int and 0 < limit <= FACT_PAGE_LIMIT, "Invalid Ledger fact limit")
    path = artifact_source_path(root, run)
    identity = artifact_file(path)
    result = None
    try:
        with observation_snapshot(path, SCHEMA, "workflow database", 5, initial=start == 0) as db:
            if db is not None and identity is not None:
                result = _read_slice(db, run, identity, start, limit)
    except sqlite3.Error as exc:
        event("database_failed", component="workflow_store", error_code=error_code(exc))
        raise Invalid(f"Workflow database: {exc}") from exc
    if identity is not None:
        require(
            artifact_file(artifact_source_path(root, run)) == identity, "Artifact source changed"
        )
    return result


def _read_slice(
    db: sqlite3.Connection, run: str, identity: tuple[int, int], start: int, limit: int
) -> ObservationSlice | None:
    row = db.execute("SELECT run_id,sha256 FROM runs WHERE current=1").fetchone()
    if row is None:
        row = db.execute(
            "SELECT run_id,sha256 FROM runs WHERE run_id=? AND sha256 IS NOT NULL", (run,)
        ).fetchone()
    if row is None:
        return None
    require(row[0] == run, "Journal does not belong to the isolated run")
    layout = db.execute(
        "SELECT shape FROM graph_collections WHERE run_id=? AND domain='run' AND name='events'",
        (run,),
    ).fetchone()
    require(layout == ("list",), "Invalid Ledger event collection")
    (last,) = db.execute(
        """SELECT MAX(ordinal) FROM graph_records
           WHERE run_id=? AND domain='run' AND collection='events'""",
        (run,),
    ).fetchone()
    head = 0 if last is None else last + 1
    require(0 <= start <= head < 2**63, "Ledger fact head regressed")
    first = db.execute(
        """SELECT name,ordinal FROM graph_records
           WHERE run_id=? AND domain='run' AND collection='events'
           ORDER BY ordinal LIMIT 1""",
        (run,),
    ).fetchone()
    require(
        (last is None and first is None) or first == ("0", 0),
        "Ledger event collection has an invalid header",
    )
    end = min(head, start + limit)
    events: list[LedgerEvent] = []
    if row[1] is None and start < end:
        records = db.execute(
            """SELECT id,name,ordinal FROM graph_records
               WHERE run_id=? AND domain='run' AND collection='events'
                 AND ordinal>=? AND ordinal<? ORDER BY ordinal LIMIT ?""",
            (run, start, end, limit),
        )
        for index, (record, key, ordinal) in enumerate(records, start=start):
            require((key, ordinal) == (str(index), index), "Invalid Ledger event order")
            events.append(_observation_event(db, record))
        require(len(events) == end - start, "Ledger event range has a gap")
    return ObservationSlice(
        identity, head, artifacts.committed_head(db, run), row[1], tuple(events)
    )


@contextmanager
def collect_artifacts(
    root: Path, run: str, window: ArtifactRange
) -> Iterator[tuple[ArtifactPage | ArtifactDeferred, Iterator[bytes]]]:
    """Read and verify one bounded live page before output can stall."""
    window.validate()
    require(window.byte_limit <= ARTIFACT_PAGE_BYTES, "Live artifact byte budget exceeded")
    path = artifact_source_path(root, run)
    identity = artifact_file(path)
    require(identity is not None, "Artifact source store is unavailable")
    chunks: tuple[bytes, ...] = ()
    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        reply = artifacts.collect(db, run, window)
        if isinstance(reply, ArtifactPage):
            with closing(artifacts.original_bytes(db, reply)) as body:
                chunks = tuple(body)
    require(artifact_file(artifact_source_path(root, run)) == identity, "Artifact source changed")
    yield reply, iter(chunks)


def get_current(root: Path) -> State:
    return sqlite_history_repository.current(root)


def release_current(root: Path, run: str) -> None:
    workflow_db.clean(root, run)


def reference(root: Path, run_id: str, *, stored_source: str | None = None) -> ArchiveReference:
    source = workflow_db.DATABASE if stored_source is None else stored_source
    path = (
        workflow_db.database_path(root)
        if source == workflow_db.DATABASE
        else relative(root, source)
    )
    return ArchiveReference(source, str(path))


def commit_archive(
    root: Path,
    state: State,
    usage: dict[str, object],
    pending: dict[str, tuple[str, str, str]],
    review: TeacherJob | None,
) -> None:
    with workflow_db.database(root) as db:
        if review is not None:
            require(
                review.kind == "accept"
                and review.incident == state["run_id"]
                and review.key() == state.get("final_teacher_event"),
                "Teacher seed identity mismatch",
            )
            review.user_sha256 = digest(review.user_instructions.encode())
            state["teacher_seed_id"] = graph_documents.write(
                db, "teacher-seed", review.model_dump(mode="json")
            )
        workflow_db.retire_shared_requests(db, state["run_id"])
        sqlite_history_repository.seal_run(db, root, state, usage, pending)
        if review is not None and state["origin"] == "direct":
            sqlite_teacher_job_repository.insert_event(db, review)
