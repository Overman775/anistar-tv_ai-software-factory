"""Verify and publish a working environment's terminal journal on the host."""

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from functools import partial
from itertools import chain, groupby, zip_longest
from operator import itemgetter
from pathlib import Path
from typing import BinaryIO, Literal, cast

from factory.contracts.admission import WorkerScope
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_state,
    sqlite_teacher_job_repository,
    workflow_db,
)
from factory.database.sqlite.adapter import artifact_file, checked_sqlite_file
from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.sqlite_history_repository import Inventory, _inventory, _sealed_state
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_DEPTH,
    ClosedJournal,
    ClosedReadBudget,
    CollectRequest,
    Run,
    bound_collect_shape,
)
from factory.runtime.contracts import State
from factory.runtime.history.artifact_ref import (
    ArtifactDocument,
    binary_references,
    validate_entries,
    verify_attachments,
)
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.state_io import parse_state
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require


def _documents(
    db: sqlite3.Connection, keys: Iterable[tuple[str, str]]
) -> Iterator[ArtifactDocument]:
    for kind, key in sorted(set(keys)):
        row = db.execute(
            "SELECT payload FROM graph_documents WHERE id=? AND kind=?", (key, kind)
        ).fetchone()
        require(row is not None, "Missing closed journal document")
        assert row is not None
        yield ArtifactDocument(kind, key, row[0])


def finite_observation_state(root: Path, run_id: str, *, terminal: bool = False) -> State | None:
    return _bound_runtime_state(root, run_id, "terminal" if terminal else "observe")


def sealed_export_state(root: Path, run_id: str) -> State | None:
    """Only a private store with no journal can yield a pre-start Git export."""
    return _bound_runtime_state(root, run_id, "export")


def _bound_runtime_state(
    root: Path, run_id: str, purpose: Literal["observe", "terminal", "export"]
) -> State | None:
    if artifact_file(workflow_db.database_path(root)) is None:
        require(purpose != "terminal", "Terminal Runtime journal is unavailable")
        return None
    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT current,sha256 IS NOT NULL,origin FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None or not row[0]:
            require(
                db.execute("SELECT 1 FROM runs WHERE current=1").fetchone() is None,
                "Journal does not belong to the isolated run",
            )
        if row is None:
            require(purpose != "terminal", "Terminal Runtime journal is not sealed")
            if purpose == "export":
                require(
                    db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is None,
                    "Journal does not belong to the isolated run",
                )
            return None
        current, sealed, origin = row
        if purpose == "export":
            require(origin == "managed", "Git export requires a managed Runtime journal")
        if not sealed:
            require(purpose == "observe", "Terminal Runtime journal is not sealed")
            return parse_state(graph_state.read(db, run_id)) if current else None
        check_source_metadata(db, run_id)
        return _sealed_state(db, run_id)[0]


def check_source_metadata(db: sqlite3.Connection, run_id: str) -> ClosedReadBudget:
    """Bound only rows needed to construct the sealed source document."""
    budget = ClosedReadBudget()
    metadata = (
        ("runs", "run_id=?", "metadata_bytes"),
        ("workflow_definitions", "run_id=?", "metadata_bytes"),
        ("graph_steps INDEXED BY sqlite_autoindex_graph_steps_2", "run_id=?", "metadata_bytes"),
        ("graph_edges INDEXED BY graph_edges_by_run", "run_id=?", "metadata_bytes"),
        (
            "graph_attempts INDEXED BY sqlite_autoindex_graph_attempts_2",
            "run_id=?",
            "metadata_bytes",
        ),
        ("graph_collections", "run_id=?", "metadata_bytes"),
        ("graph_records INDEXED BY graph_records_by_run", "run_id=?", "metadata_bytes"),
        (
            "graph_fields f JOIN graph_records r INDEXED BY graph_records_by_run ON r.id=f.record_id",
            "r.run_id=?",
            "f.metadata_bytes",
        ),
        ("artifacts INDEXED BY sqlite_autoindex_artifacts_2", "run_id=?", "metadata_bytes"),
        ("sealed_artifacts INDEXED BY sealed_artifacts_by_run", "run_id=?", "metadata_bytes"),
        (
            """packet_deliveries p INDEXED BY packet_deliveries_by_artifact
            JOIN artifacts a INDEXED BY sqlite_autoindex_artifacts_2 USING(artifact_id)""",
            "a.run_id=?",
            "p.metadata_bytes + a.metadata_bytes",
        ),
        ("lesson_searches", "run_id=?", "metadata_bytes"),
        (
            "lesson_hits h JOIN lesson_searches s ON s.id=h.search_id",
            "s.run_id=?",
            "h.metadata_bytes",
        ),
        (
            "lesson_search_evidence e JOIN lesson_searches s ON s.id=e.search_id",
            "s.run_id=?",
            "e.metadata_bytes",
        ),
        (
            """report_lessons l INDEXED BY report_lessons_by_report
            JOIN artifacts a INDEXED BY sqlite_autoindex_artifacts_2 ON a.artifact_id=l.report_id""",
            "a.run_id=?",
            "l.metadata_bytes + a.metadata_bytes",
        ),
        (
            "graph_documents",
            """id IN (
            SELECT document_id FROM artifacts INDEXED BY sqlite_autoindex_artifacts_2 WHERE run_id=?
            UNION SELECT teacher_seed_id FROM runs WHERE run_id=?
        )""",
            "metadata_bytes",
        ),
    )
    for source, predicate, size in metadata:
        count, payload = db.execute(
            f"""SELECT count(*),coalesce(sum(size),0) FROM (
                SELECT {size} AS size FROM {source} WHERE {predicate} LIMIT ?
            )""",
            (*(run_id,) * predicate.count("?"), budget.members_left + 1),
        ).fetchone()
        budget.take(payload, count)
    fields = db.execute(
        """SELECT f.record_id,f.ordinal,f.parent FROM graph_records r INDEXED BY graph_records_by_run
           JOIN graph_fields f ON f.record_id=r.id WHERE r.run_id=?
           ORDER BY f.record_id,f.ordinal""",
        (run_id,),
    )
    for _, rows in groupby(fields, key=itemgetter(0)):
        depths = bytearray()
        for _, ordinal, parent in rows:
            require(
                ordinal == len(depths)
                and (parent == -1 if ordinal == 0 else 0 <= parent < ordinal),
                "Invalid closed journal field ownership",
            )
            depth = 0 if parent == -1 else depths[parent] + 1
            require(
                depth <= CLOSED_JOURNAL_DEPTH, "Closed journal source nesting exceeds its limit"
            )
            depths.append(depth)
    for (raw,) in db.execute(
        """SELECT payload FROM graph_documents WHERE id IN (
            SELECT document_id FROM artifacts INDEXED BY sqlite_autoindex_artifacts_2 WHERE run_id=?
            UNION SELECT teacher_seed_id FROM runs WHERE run_id=?
        )""",
        (run_id, run_id),
    ):
        budget.take(0, bound_collect_shape(raw, budget.members_left))
    return budget


def _capture_review(
    root: Path, state: State, budget: ClosedReadBudget
) -> tuple[dict[str, str], tuple[ArtifactDocument, ...]]:
    from factory.database.sqlite import review_db
    from factory.review.command_execution import capture_command_evidence
    from factory.review.report_versions import evidence_requests

    requested, not_started = evidence_requests(state)
    if not requested:
        if not_started and review_db.database_path(root).is_file():
            with review_db.database(root) as source:
                source.execute("BEGIN")
                review_db.verify_not_started(source, not_started)
        return {}, ()
    with review_db.database(root) as source, closing(sqlite3.connect(":memory:")) as selected:
        source.execute("BEGIN")
        check_layout(selected, REVIEW_SCHEMA, "closed Review documents", initialize=True)
        selected.commit()
        selected.execute("BEGIN")
        checked: set[tuple[str, str]] = set()

        def inspect_payload(payload: bytes | str) -> None:
            budget.take(0, bound_collect_shape(payload, budget.members_left))

        def inspect_document(kind: str, key: str) -> None:
            address = kind, key
            if address in checked:
                return
            row = source.execute(
                "SELECT metadata_bytes FROM graph_documents WHERE kind=? AND id=?",
                address,
            ).fetchone()
            require(row is not None, "Missing document in bounded Review cut")
            assert row is not None
            budget.take(row[0])
            (payload,) = source.execute(
                "SELECT payload FROM graph_documents WHERE kind=? AND id=?",
                address,
            ).fetchone()
            inspect_payload(payload)
            checked.add(address)

        def inspect_transition(row: review_db.ReviewTransition) -> None:
            inspect_document("process-state", row.state_id)
            inspect_document("process-result", row.result_id)

        ids = review_db.capture_cuts(
            source,
            selected,
            requested,
            not_started,
            partial(
                capture_command_evidence,
                root,
                reserve=budget.take,
                inspect_json=inspect_payload,
            ),
            reserve_metadata=budget.take,
            inspect_document=inspect_document,
            inspect_transition=inspect_transition,
        )
        keys = selected.execute("SELECT kind,id FROM graph_documents")
        return ids, tuple(_documents(selected, keys))


def capture_closed_journal(
    db: sqlite3.Connection, root: Path, request: CollectRequest
) -> ClosedJournal:
    require(
        db.in_transaction and request.purpose == "closure" and request.result is not None,
        "Closure requires one stable run snapshot",
    )
    run_id = request.source.address.run_id
    budget = check_source_metadata(db, run_id)
    item = _verify_source(db, run_id)
    keys = [
        (descriptor.kind, descriptor.document_id)
        for descriptor in item.descriptors.values()
        if descriptor.document_id is not None
    ]
    if (seed := item.state.get("teacher_seed_id")) is not None:
        keys.append(("teacher-seed", seed))
    origin, source_allowed = db.execute(
        "SELECT collection_binding,source_collection FROM runs WHERE run_id=?", (run_id,)
    ).fetchone()
    rows = item.evidence
    review_cuts, review_documents = _capture_review(root, item.state, budget)
    return ClosedJournal.model_validate(
        {
            "source": request.source,
            "profile_id": request.profile_id,
            "collection": request.collection,
            "result": request.result,
            "seal": item.seal,
            "state": graph_state.read(db, run_id),
            "source_collection": bool(source_allowed),
            "collection_binding": origin,
            "entries": artifacts.closed_entries(db, run_id),
            "documents": tuple(_documents(db, keys)),
            "packets": tuple(rows.packets),
            "searches": tuple(rows.searches),
            "hits": tuple(rows.hits),
            "search_evidence": tuple(rows.search_evidence),
            "applications": tuple(rows.applications),
            "review_cuts": review_cuts,
            "review_documents": review_documents,
        }
    )


def closed_state(journal: ClosedJournal) -> State:
    """Check the persisted State schema and keep the original nested key order."""
    parse_state(journal.state)
    return cast(State, journal.state)


def _load_documents(db: sqlite3.Connection, documents: tuple[ArtifactDocument, ...]) -> None:
    keys = {(document.kind, document.key) for document in documents}
    require(len(keys) == len(documents), "Repeated closure document")
    for document in documents:
        graph_documents.import_document(db, document.kind, document.key, document.payload)


def check_closed_documents(journal: ClosedJournal) -> None:
    """Preflight every embedded JSON string before importing any document."""
    budget = ClosedReadBudget()
    for document in chain(journal.documents, journal.review_documents):
        payload = document.payload
        require(0 < len(payload) <= budget.bytes_left, "Closed journal exceeds its metadata budget")
        try:
            for offset in range(0, len(payload), 4096):
                budget.take(len(payload[offset : offset + 4096].encode()), 0)
        except UnicodeError:
            raise Invalid("Invalid closed journal document text") from None
        budget.take(0, bound_collect_shape(payload, budget.members_left))


def verify_closed_review(journal: ClosedJournal, target: sqlite3.Connection | None = None) -> None:
    """Verify the exact Review claims or retain them in the accepting Review store."""
    check_closed_documents(journal)
    _verify_closed_review(journal, closed_state(journal), target)


def _verify_closed_review(
    journal: ClosedJournal, state: State, target: sqlite3.Connection | None
) -> None:
    from factory.database.sqlite import review_db
    from factory.review.report_versions import evidence_requests

    requested, _ = evidence_requests(state)
    with closing(sqlite3.connect(":memory:")) as db:
        check_layout(db, REVIEW_SCHEMA, "closed Review documents", initialize=True)
        db.commit()
        db.execute("BEGIN")
        _load_documents(db, journal.review_documents)
        require(review_db.cut_ids(db) == journal.review_cuts, "Closed Review identities differ")
        review_db.transfer_cuts(
            db, target if target is not None else db, requested, journal.review_cuts
        )


def verify_closed_journal(journal: ClosedJournal) -> dict[tuple[str, str], object]:
    """Recompute the original leaf seal from ordered metadata, without artifact bytes."""
    from factory.runtime.workflow_config import pinned_definitions

    check_closed_documents(journal)
    state = closed_state(journal)
    run_id = journal.source.address.run_id
    profile = state["config"]["_project"]["data"]["id"]
    require(state["run_id"] == run_id, "Closed State is for another run")
    require(state["status"] in {"completed", "cancelled"}, "Invalid terminal inventory")
    pinned_definitions(state)
    if journal.profile_id is not None:
        require(
            state["origin"] == "managed" and profile == journal.profile_id,
            "Closed State is for another launch profile",
        )
    grant = journal.collection
    if journal.collection_binding is not None:
        require(
            grant is not None
            and journal.profile_id is not None
            and journal.source.start_attempt_id is not None,
            "Closed policy requires the original worker scope",
        )
        assert grant is not None
        assert journal.profile_id is not None and journal.source.start_attempt_id is not None
        scope = WorkerScope(
            address=journal.source.address,
            resource_id=journal.source.resource_id,
            start_attempt_id=journal.source.start_attempt_id,
        )
        require(
            journal.collection_binding == grant.identity(scope, journal.profile_id)
            and (grant.allowed or not journal.source_collection),
            "Closed source collection differs from its grant",
        )
    else:
        require(
            not journal.source_collection,
            "Closed source claims collection without a grant",
        )
    validate_entries(journal.entries, run_id)
    keys = {
        (entry.descriptor.kind, entry.descriptor.document_id)
        for entry in journal.entries
        if entry.descriptor.document_id is not None
    }
    if (seed := state.get("teacher_seed_id")) is not None:
        keys.add(("teacher-seed", seed))
    require(
        keys == {(document.kind, document.key) for document in journal.documents},
        "Closed journal has missing or unrelated documents",
    )
    with closing(sqlite3.connect(":memory:")) as db:
        check_layout(db, SCHEMA, "closed journal metadata", initialize=True)
        _load_documents(db, journal.documents)
        db.execute(
            """INSERT INTO runs(run_id,revision,status,workspace,summary,project_id,current,origin,
                teacher_seed_id,collection_binding,source_collection)
               VALUES (?,?,?,?,?,?,0,?,?,?,?)""",
            (
                run_id,
                state["revision"],
                state["status"],
                state["workspace"],
                state.get("summary"),
                profile,
                state["origin"],
                seed,
                journal.collection_binding,
                journal.source_collection,
            ),
        )
        graph_state.write(db, state)
        db.executemany(
            """INSERT INTO sealed_artifacts(run_id,path,kind,node_id,dispatch_id,sha256,document_id)
               VALUES (?,?,?,?,?,?,?)""",
            ((run_id, *entry.descriptor.logical()[:-1]) for entry in journal.entries),
        )
        rows = graph_state.ClosedRows(
            list(journal.packets),
            list(journal.searches),
            list(journal.hits),
            list(journal.search_evidence),
            list(journal.applications),
        )
        require(graph_state.seal(db, run_id, rows) == journal.seal, "Closed journal digest differs")
        documents = {(kind, key): graph_documents.read(db, kind, key) for kind, key in keys}
        inventory = {entry.descriptor.path: entry.descriptor for entry in journal.entries}
        for (kind, _), document in documents.items():
            if kind in {"packet", "inline-packet"}:
                verify_attachments(binary_references(run_id, document), inventory)
        event = state.get("final_teacher_event")
        require(
            (event is not None) == (seed is not None) == (state["status"] == "completed"),
            "Missing or unexpected Teacher seed",
        )
        if seed is not None:
            job = TeacherJob.model_validate_json(json.dumps(documents["teacher-seed", seed]))
            require(
                job.kind == "accept"
                and job.incident == run_id
                and job.source == state.get("archive_path")
                and job.key() == event
                and job.user_sha256 == digest(job.user_instructions.encode()),
                "Teacher seed identity mismatch",
            )
    _verify_closed_review(journal, state, None)
    return documents


def accept_closed_journal(
    db: sqlite3.Connection,
    root: Path,
    run: Run,
    journal: ClosedJournal,
    tail: BinaryIO | None,
    *,
    allowed: bool,
) -> None:
    """Keep original rows for a shared store, or import the verified logical closure."""
    require(db.in_transaction, "Closed history acceptance requires the owner transaction")
    state = closed_state(journal)
    require(
        state["origin"] == "managed"
        and journal.profile_id == run.profile_id == state["config"]["_project"]["data"]["id"]
        and journal.collection == run.collection,
        "Closed journal disagrees with its project owner",
    )
    if tail is None:
        artifacts.verify_original_inventory(db, run.id, journal.entries)
    else:
        _import_closed_journal(db, root, journal, state, tail)
    record = _inventory(db, run.id)
    require(
        record.seal == journal.seal
        and record.inventory_digest == inventory_identity(journal)
        and artifacts.closed_entries(db, run.id) == journal.entries,
        "Accepted inventory differs from the sealed input",
    )
    if (seed := record.teacher_seed) is not None:
        checkout = f"refs/heads/{run.source_branch}" if run.source_branch is not None else None
        require(seed.checkout == checkout, "Archived Teacher checkout changed")
        require(
            db.execute("SELECT 1 FROM teacher_jobs WHERE id=?", (seed.key(),)).fetchone() is None,
            "Managed Teacher job already exists before result acceptance",
        )
        sqlite_teacher_job_repository.insert_event(db, seed, eligible=allowed)
    _accept_collection(db, record, run.id, allowed)


def inventory_identity(journal: ClosedJournal) -> str:
    return graph_identity(
        [
            item.descriptor.logical()
            for item in sorted(journal.entries, key=lambda e: e.descriptor.path)
        ]
    )


def _import_closed_journal(
    db: sqlite3.Connection, root: Path, journal: ClosedJournal, state: State, tail: BinaryIO
) -> None:
    run = state["run_id"]
    require(
        db.execute("SELECT 1 FROM runs WHERE run_id=?", (run,)).fetchone() is None,
        "Separate closure conflicts with an existing run",
    )
    seed = state.get("teacher_seed_id")
    for doc in journal.documents:
        if doc.kind == "teacher-seed":
            graph_documents.import_document(db, doc.kind, doc.key, doc.payload)
    db.execute(
        """INSERT INTO runs(run_id,revision,status,workspace,summary,project_id,current,origin,
            teacher_seed_id,collection_binding,source_collection)
           VALUES (?,?,?,?,?,?,0,?,?,?,?)""",
        (
            run,
            state["revision"],
            state["status"],
            state["workspace"],
            state.get("summary"),
            journal.profile_id,
            state["origin"],
            seed,
            journal.collection_binding,
            journal.source_collection,
        ),
    )
    graph_state.write(db, state)
    artifacts.promote(
        db,
        run,
        journal.entries,
        tuple(doc for doc in journal.documents if doc.kind != "teacher-seed"),
        tail,
    )
    _import_closed_rows(db, run, journal)
    db.execute("UPDATE runs SET sha256=? WHERE run_id=?", (journal.seal, run))
    db.execute(
        "INSERT INTO history_bindings(run_id,source,target) VALUES (?,?,?)",
        (run, state["workspace"], str(root)),
    )


def _import_closed_rows(db: sqlite3.Connection, run: str, journal: ClosedJournal) -> None:
    owners = dict(db.execute("SELECT path,artifact_id FROM artifacts WHERE run_id=?", (run,)))
    db.executemany(
        """INSERT INTO packet_deliveries(artifact_id,recipient,source_hash,revision,served,acknowledged)
           VALUES (?,?,?,?,?,?)""",
        ((owners[path], *fields) for path, *fields in journal.packets),
    )
    db.executemany(
        "INSERT INTO report_lessons(report_id,lesson_id,revision,result,outcome) VALUES (?,?,?,?,?)",
        ((owners[path], *fields) for path, *fields in journal.applications),
    )
    searches: dict[int, int | None] = {}
    for ordinal, at, *fields in journal.searches:
        require(ordinal == len(searches), "Invalid closed search order")
        searches[ordinal] = db.execute(
            """INSERT INTO lesson_searches(at,run_id,node_id,dispatch_id,elapsed_ms,status,
                query_sha256,error_type,source_collection) VALUES (?,?,?,?,?,?,?,?,?)""",
            (at, run, *fields),
        ).lastrowid
    db.executemany(
        "INSERT INTO lesson_hits(search_id,ordinal,lesson_id,scope,revision) VALUES (?,?,?,?,?)",
        ((searches[ordinal], *fields) for ordinal, *fields in journal.hits),
    )
    db.executemany(
        "INSERT INTO lesson_search_evidence(search_id,query,catalog_sha256) VALUES (?,?,?)",
        ((searches[ordinal], *fields) for ordinal, *fields in journal.search_evidence),
    )


def project_journal(root: Path, path: Path, run_id: str, source_branch: str | None) -> None:
    """Copy verified source facts for transport or local inspection without accepting them."""
    require(checked_sqlite_file(path).is_file(), "Isolated run journal is unavailable")
    target = workflow_db.database_path(root, control=True)
    uri = path.as_uri() + "?mode=ro"
    try:
        if target.is_file() and target.samefile(path):
            with workflow_db.database(root, control=True) as db:
                db.execute("BEGIN IMMEDIATE")
                record = _verify_source(db, run_id)
                _project(db, db, root, run_id, source_branch, record)
            return
        preflight_recovery(path, SCHEMA, "isolated Implement journal", 5)
        with closing(sqlite3.connect(uri, uri=True)) as source:
            source.execute("BEGIN")
            check_layout(source, SCHEMA, "isolated Implement journal")
            record = _verify_source(source, run_id)
            with workflow_db.database(root, control=True) as db:
                db.execute("ATTACH DATABASE ? AS source_db", (uri,))
                db.execute("BEGIN IMMEDIATE")
                _project(db, source, root, run_id, source_branch, record)
    except sqlite3.Error as exc:
        raise Invalid(f"Isolated Implement journal: {exc}") from exc


def export_journal(
    source: sqlite3.Connection, target: sqlite3.Connection, path: Path, run_id: str
) -> None:
    """Project a single sealed run without a writable history binding."""
    require(source.in_transaction, "Export requires a stable owner snapshot")
    record = _verify_source(source, run_id)
    target.execute("ATTACH DATABASE ? AS source_db", (path.as_uri() + "?mode=ro",))
    _project(target, source, None, run_id, None, record)


def _verify_source(source: sqlite3.Connection, run_id: str) -> Inventory:
    try:
        record = _inventory(source, run_id)
    except FileNotFoundError as exc:
        raise Invalid("Isolated Implement journal is not sealed") from exc
    record.verify_artifacts(source)
    return record


def _accept_collection(
    db: sqlite3.Connection, record: Inventory, run_id: str, allowed: bool
) -> None:
    db.execute(
        "UPDATE runs SET accepted_collection=?,otlp_eligible=? WHERE run_id=?",
        (allowed, allowed, run_id),
    )
    if record.teacher_seed is not None:
        db.execute(
            "UPDATE teacher_jobs SET otlp_eligible=? WHERE id=? AND done=0",
            (allowed, record.teacher_seed.key()),
        )
    if not allowed:
        return
    workflow_db.enqueue_trace(db, "run", run_id)
    for search_id, at in db.execute(
        "SELECT id,at FROM lesson_searches WHERE run_id=? AND source_collection=1 ORDER BY id",
        (run_id,),
    ):
        workflow_db.enqueue_trace(db, "search", search_id, at=at)


def _verify_artifact_order(db: sqlite3.Connection, source: sqlite3.Connection, run_id: str) -> None:
    # The canonical path seal omits transport ordinals. Compare the original read snapshot.
    query = "SELECT ordinal,path FROM artifacts WHERE run_id=? ORDER BY ordinal"
    with (
        closing(source.execute(query, (run_id,))) as expected,
        closing(db.execute(query, (run_id,))) as imported,
    ):
        require(
            all(left == right for left, right in zip_longest(expected, imported)),
            "Imported artifact order differs from source journal",
        )


def _project(
    db: sqlite3.Connection,
    source: sqlite3.Connection,
    root: Path | None,
    run_id: str,
    source_branch: str | None,
    record: Inventory,
) -> None:
    digest = record.seal
    previous = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone()
    seed = record.teacher_seed
    if seed is not None and root is not None:
        expected_checkout = f"refs/heads/{source_branch}" if source_branch is not None else None
        require(seed.checkout == expected_checkout, "Archived Teacher checkout changed")
    if previous is not None:
        require(previous[0] == digest, "Host journal already has a different run with this ID")
        if source is not db:
            _inventory(db, run_id).verify_artifacts(db)
            _verify_artifact_order(db, source, run_id)
        return
    if seed is not None:
        key, kind, payload = source.execute(
            "SELECT id,kind,payload FROM graph_documents WHERE id=?",
            (record.state["teacher_seed_id"],),
        ).fetchone()
        graph_documents.import_document(db, kind, key, payload)
    db.execute(
        """INSERT INTO runs(run_id,status,revision,workspace,summary,project_id,current,origin,teacher_seed_id,
        collection_binding,source_collection)
        SELECT run_id,status,revision,workspace,summary,project_id,0,origin,teacher_seed_id,
        collection_binding,source_collection
        FROM source_db.runs WHERE run_id=?""",
        (run_id,),
    )
    graph_state.write(db, record.state)
    for key, kind, payload in source.execute(
        """SELECT d.id,d.kind,d.payload FROM graph_documents d
        WHERE d.id IN (SELECT document_id FROM artifacts WHERE run_id=?)
        ORDER BY d.rowid""",
        (run_id,),
    ):
        graph_documents.import_document(db, kind, key, payload)
    db.execute(
        """INSERT OR IGNORE INTO artifact_blobs(sha256,body)
        SELECT b.sha256,b.body FROM source_db.artifact_blobs b JOIN source_db.artifacts a
        ON a.sha256=b.sha256 WHERE a.run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT INTO artifacts(run_id,ordinal,path,kind,sha256,node_id,dispatch_id,document_id)
        SELECT run_id,ordinal,path,kind,sha256,node_id,dispatch_id,document_id
        FROM source_db.artifacts WHERE run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT INTO packet_deliveries(artifact_id,recipient,source_hash,revision,served,acknowledged)
        SELECT target.artifact_id,d.recipient,d.source_hash,d.revision,d.served,d.acknowledged
        FROM source_db.packet_deliveries d JOIN source_db.artifacts source USING(artifact_id)
        JOIN artifacts target ON target.run_id=source.run_id AND target.path=source.path
        WHERE source.run_id=?""",
        (run_id,),
    )
    db.execute(
        """INSERT INTO report_lessons(report_id,lesson_id,revision,result,outcome)
        SELECT target.artifact_id,l.lesson_id,l.revision,l.result,l.outcome
        FROM source_db.report_lessons l JOIN source_db.artifacts source ON source.artifact_id=l.report_id
        JOIN artifacts target ON target.run_id=source.run_id AND target.path=source.path
        WHERE source.run_id=?""",
        (run_id,),
    )
    for (search,) in db.execute(
        "SELECT id FROM source_db.lesson_searches WHERE run_id=? ORDER BY id", (run_id,)
    ):
        copy = db.execute(
            """INSERT INTO lesson_searches(at,run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256,error_type,source_collection)
            SELECT at,run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256,error_type,source_collection
            FROM source_db.lesson_searches WHERE id=?""",
            (search,),
        ).lastrowid
        db.execute(
            """INSERT INTO lesson_hits(search_id,ordinal,lesson_id,scope,revision)
            SELECT ?,ordinal,lesson_id,scope,revision FROM source_db.lesson_hits WHERE search_id=?""",
            (copy, search),
        )
        db.execute(
            """INSERT INTO lesson_search_evidence(search_id,query,catalog_sha256)
            SELECT ?,query,catalog_sha256 FROM source_db.lesson_search_evidence WHERE search_id=?""",
            (copy, search),
        )
    db.execute(
        """INSERT INTO sealed_artifacts(run_id,path,kind,node_id,dispatch_id,sha256,document_id)
        SELECT run_id,path,kind,node_id,dispatch_id,sha256,document_id
        FROM source_db.sealed_artifacts WHERE run_id=?""",
        (run_id,),
    )
    db.execute("UPDATE runs SET sha256=? WHERE run_id=?", (digest, run_id))
    existing = _inventory(db, run_id)
    require(
        existing.inventory_digest == record.inventory_digest, "Imported artifact inventory differs"
    )
    existing.verify_artifacts(db)
    _verify_artifact_order(db, source, run_id)
    if root is not None:
        db.execute(
            "INSERT INTO history_bindings(run_id,source,target) VALUES (?,?,?)",
            (run_id, record.state["workspace"], str(root)),
        )
