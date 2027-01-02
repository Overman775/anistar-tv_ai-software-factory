"""Immutable run references to content-addressed bytes in the workflow database."""

import sqlite3
from collections.abc import Generator, Iterator
from hashlib import file_digest, sha256
from io import BytesIO
from typing import BinaryIO

from factory import file_reader
from factory.database.sqlite import graph_documents
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    ArtifactDeferred,
    ArtifactDocument,
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
    binary_references,
    validate_entries,
    verify_attachments,
)
from factory.runtime.history.artifact_ref import Artifact as Artifact
from factory.runtime.history.artifact_ref import Descriptor as Descriptor
from factory.runtime.workflow_core import digest, require


def committed_head(db: sqlite3.Connection, run: str) -> int:
    """Seek the last run-local ordinal without counting rows or reading bodies."""
    return int(
        db.execute(
            "SELECT COALESCE(max(ordinal)+1,0) FROM artifacts WHERE run_id=?", (run,)
        ).fetchone()[0]
    )


_ENTRY_COLUMNS = (
    "a.ordinal,a.path,a.kind,a.node_id,a.dispatch_id,a.sha256,a.document_id,length(b.body)"
)


def _entries(rows: sqlite3.Cursor) -> Iterator[ArtifactEntry]:
    for ordinal, *values in rows:
        require(values[-1] is not None, "Artifact body is missing")
        yield ArtifactEntry(ordinal, Descriptor(*values))


def _original_entries(
    db: sqlite3.Connection, run: str, start: int, until: int, limit: int
) -> Iterator[ArtifactEntry]:
    return _entries(
        db.execute(
            f"""SELECT {_ENTRY_COLUMNS} FROM artifacts a LEFT JOIN artifact_blobs b USING(sha256)
            WHERE a.run_id=? AND a.ordinal>=? AND a.ordinal<? ORDER BY a.ordinal LIMIT ?""",
            (run, start, until, limit),
        )
    )


def collect(
    db: sqlite3.Connection, run: str, window: ArtifactRange
) -> ArtifactPage | ArtifactDeferred:
    window.validate()
    head = committed_head(db, run)
    require(window.until <= head, "Requested artifact boundary exceeds committed head")
    entries: list[ArtifactEntry] = []
    remaining = window.byte_limit
    for entry in _original_entries(db, run, window.start, window.until, window.limit):
        size = entry.descriptor.size
        if size > remaining:
            if entries:
                break
            deferred = ArtifactDeferred(run, window, head, entry)
            deferred.validate()
            return deferred
        entries.append(entry)
        remaining -= size
    page = ArtifactPage(run, window, head, tuple(entries))
    page.validate()
    return page


def collect_closed_artifact(
    db: sqlite3.Connection,
    run: str,
    window: ArtifactRange,
    seal: str,
    *,
    metadata_limit: int,
    run_metadata_limit: int,
) -> ArtifactPage:
    """Check a complete ordered range against the seal in one snapshot."""
    window.validate_closed()
    require(db.in_transaction, "Stopped collection requires a stable snapshot")
    run_size = db.execute("SELECT metadata_bytes FROM runs WHERE run_id=?", (run,)).fetchone()
    require(
        run_size is not None and run_size[0] <= run_metadata_limit,
        "Terminal artifact journal metadata is missing or exceeds its limit",
    )
    sealed = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run,)).fetchone()
    require(sealed == (seal,), "Artifact source journal seal differs")
    # Bound the live paths before joining on them. Check both inventories before decoding text.
    bounds = run, window.start, window.until
    live_count, live_size = db.execute(
        """SELECT count(*),sum(metadata_bytes) FROM artifacts INDEXED BY sqlite_autoindex_artifacts_2
           WHERE run_id=? AND ordinal>=? AND ordinal<?""",
        bounds,
    ).fetchone()
    require(
        live_count == window.limit and live_size <= metadata_limit,
        "Terminal artifact metadata is missing or exceeds its limit",
    )
    sealed_range = """FROM artifacts a INDEXED BY sqlite_autoindex_artifacts_2
        JOIN sealed_artifacts s ON s.run_id=a.run_id AND s.path=a.path
        WHERE a.run_id=? AND a.ordinal>=? AND a.ordinal<?"""
    sealed_count, sealed_size = db.execute(
        f"SELECT count(*),sum(s.metadata_bytes) {sealed_range}", bounds
    ).fetchone()
    require(
        sealed_count == window.limit and sealed_size <= metadata_limit - live_size,
        "Terminal sealed artifact metadata is missing or exceeds its limit",
    )
    reply = collect(db, run, window)
    require(
        isinstance(reply, ArtifactPage) and reply.end == window.until,
        "Terminal artifact exceeds its byte limit",
    )
    assert isinstance(reply, ArtifactPage)
    originals = db.execute(
        f"""SELECT s.path,s.kind,s.node_id,s.dispatch_id,s.sha256,s.document_id
            {sealed_range} ORDER BY a.ordinal""",
        bounds,
    ).fetchall()
    require(
        originals == [tuple(entry.descriptor.logical()[:-1]) for entry in reply.entries]
        and window.byte_limit == max(1, sum(entry.descriptor.size for entry in reply.entries)),
        "Terminal artifact differs from its sealed reference or exact byte limit",
    )
    return reply


def _compare_original(
    db: sqlite3.Connection, run: str, start: int, entries: tuple[ArtifactEntry, ...]
) -> None:
    end = start + len(entries)
    require(
        tuple(_original_entries(db, run, start, end, len(entries))) == entries,
        "Artifact range differs from original rows",
    )


def original_bytes(db: sqlite3.Connection, page: ArtifactPage) -> Generator[bytes]:
    """Stream the original bytes. Close the generator before closing the snapshot."""
    page.validate()
    run = page.run_id
    _compare_original(db, run, page.window.start, page.entries)
    for entry in page.entries:
        descriptor = entry.descriptor
        yield from contents(db, run, descriptor.path, descriptor.sha256)


def live_descriptors(db: sqlite3.Connection, run: str) -> dict[str, Descriptor]:
    return {
        row[0]: Descriptor(*row)
        for row in db.execute(
            """SELECT a.path,a.kind,a.node_id,a.dispatch_id,a.sha256,a.document_id,length(b.body)
               FROM artifacts a LEFT JOIN artifact_blobs b USING(sha256)
               WHERE a.run_id=?""",
            (run,),
        )
    }


def closed_descriptors(db: sqlite3.Connection, run: str) -> dict[str, Descriptor]:
    descriptors: dict[str, Descriptor] = {}
    live = live_descriptors(db, run)
    for original in db.execute(
        """SELECT path,kind,node_id,dispatch_id,sha256,document_id FROM sealed_artifacts
           WHERE run_id=? ORDER BY path""",
        (run,),
    ):
        path = original[0]
        current = live.pop(path, None)
        require(current is not None, f"Missing or changed artifact: {path}")
        assert current is not None
        require(
            list(original) == current.logical()[:-1] and current.size is not None,
            f"Sealed artifact inventory mismatch: {path}",
        )
        descriptors[path] = current
    require(not live, "Extra artifact inventory entry")
    return descriptors


def contents(db: sqlite3.Connection, run: str, name: str, checksum: str) -> Iterator[bytes]:
    row = db.execute(
        """SELECT b.rowid FROM artifacts a JOIN artifact_blobs b ON a.sha256=b.sha256
           WHERE a.run_id=? AND a.path=? AND a.sha256=?""",
        (run, name, checksum),
    ).fetchone()
    require(row is not None, f"Missing or changed artifact: {name}")
    assert row is not None
    yield from _blob_chunks(db, row[0], checksum, name)


def _blob_chunks(db: sqlite3.Connection, blob_id: int, checksum: str, name: str) -> Iterator[bytes]:
    measured = sha256()
    with db.blobopen("artifact_blobs", "body", blob_id, readonly=True) as blob:
        while chunk := blob.read(ARTIFACT_CHUNK_BYTES):
            measured.update(chunk)
            yield chunk
    require(measured.hexdigest() == checksum, f"Artifact digest mismatch: {name}")


def verify_manifest(db: sqlite3.Connection, run: str, expected: dict[str, str]) -> None:
    rows = db.execute(
        """SELECT a.path,a.sha256,b.rowid FROM artifacts a
                         LEFT JOIN artifact_blobs b ON b.sha256=a.sha256 WHERE a.run_id=?""",
        (run,),
    ).fetchall()
    require(len(rows) == len(expected), "Missing or changed artifact inventory")
    checked: set[str] = set()
    for path, checksum, blob_id in rows:
        require(
            expected.get(path) == checksum and blob_id is not None,
            f"Missing or changed artifact: {path}",
        )
        if checksum not in checked:
            for _ in _blob_chunks(db, blob_id, checksum, path):
                pass
            checked.add(checksum)
    inventory = live_descriptors(db, run)
    for item in inventory.values():
        if item.kind in {"packet", "inline-packet"}:
            item.validate(run)
            assert item.document_id is not None
            packet = graph_documents.read(db, item.kind, item.document_id)
            verify_attachments(binary_references(run, packet), inventory)


def read(db: sqlite3.Connection, run: str, name: str, checksum: str) -> bytes:
    return b"".join(contents(db, run, name, checksum))


def _body_chunks(stream: BinaryIO, size: int) -> Iterator[bytes]:
    while size:
        limit = min(size, ARTIFACT_CHUNK_BYTES)
        chunk = stream.read(limit)
        require(chunk and len(chunk) <= limit, "Incomplete artifact body")
        size -= len(chunk)
        yield chunk


def verify_stream(entries: tuple[ArtifactEntry, ...], stream: BinaryIO) -> None:
    """Verify the complete local collect output before taking the SQLite write lock."""
    start = stream.tell()
    for entry in entries:
        descriptor = entry.descriptor
        checksum = sha256()
        for chunk in _body_chunks(stream, descriptor.size):
            checksum.update(chunk)
        require(checksum.hexdigest() == descriptor.sha256, "Collected artifact digest mismatch")
    _end_of_stream(stream)
    stream.seek(start)


def _end_of_stream(stream: BinaryIO) -> None:
    require(stream.read(1) == b"", "Extra bytes after artifact bodies")


def _put_body(
    db: sqlite3.Connection, checksum: str, size: int, stream: BinaryIO, *, existing: bool = False
) -> None:
    """Consume one exact body and compare the actual bytes on hash reuse."""
    inserted = (
        not existing
        and db.execute(
            "INSERT INTO artifact_blobs(sha256,body) VALUES (?,zeroblob(?)) ON CONFLICT DO NOTHING",
            (checksum, size),
        ).rowcount
        == 1
    )
    row = db.execute(
        "SELECT rowid,length(body) FROM artifact_blobs WHERE sha256=?", (checksum,)
    ).fetchone()
    require(row is not None and row[1] == size, "Stored artifact body size mismatch")
    assert row is not None
    copied = sha256()
    with db.blobopen("artifact_blobs", "body", row[0], readonly=not inserted) as blob:
        for chunk in _body_chunks(stream, size):
            copied.update(chunk)
            if inserted:
                blob.write(chunk)
            else:
                require(blob.read(len(chunk)) == chunk, "Stored artifact body content mismatch")
    require(copied.hexdigest() == checksum, "Artifact changed while saving")


def _link(db: sqlite3.Connection, run: str, ordinal: int, descriptor: Descriptor) -> sqlite3.Cursor:
    return db.execute(
        """INSERT INTO artifacts(run_id,ordinal,path,kind,sha256,node_id,dispatch_id,document_id)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id,path) DO NOTHING""",
        (
            run,
            ordinal,
            descriptor.path,
            descriptor.kind,
            descriptor.sha256,
            descriptor.node_id,
            descriptor.dispatch_id,
            descriptor.document_id,
        ),
    )


def put(db: sqlite3.Connection, run: str, item: Artifact) -> str:
    stream: BinaryIO
    if isinstance(item.source, bytes):
        checksum = digest(item.source)
        size = len(item.source)
        stream = BytesIO(item.source)
    else:
        stream = file_reader.open_binary(item.source)
    with stream:
        if not isinstance(item.source, bytes):
            checksum = file_digest(stream, "sha256").hexdigest()
            size = stream.seek(0, 2)
            stream.seek(0)
        require(
            item.expected is None or item.expected == checksum,
            f"Artifact digest mismatch: {item.name}",
        )
        _put_body(db, checksum, size, stream)
        _end_of_stream(stream)
        document_id = (
            graph_documents.write(db, item.kind, item.document)
            if item.document is not None
            else None
        )
        reference = _link(
            db,
            run,
            committed_head(db, run),
            Descriptor(item.name, item.kind, item.node, item.dispatch, checksum, document_id, size),
        )
        row = db.execute(
            "SELECT sha256,kind,node_id,dispatch_id,document_id FROM artifacts WHERE run_id=? AND path=?",
            (run, item.name),
        ).fetchone()
        require(
            row == (checksum, item.kind, item.node, item.dispatch, document_id),
            f"Immutable artifact differs: {item.name}",
        )
        if reference.rowcount and item.kind == "report" and isinstance(item.document, dict):
            report = item.document["report"]
            db.executemany(
                "INSERT INTO report_lessons VALUES (?,?,?,?,?)",
                (
                    (
                        reference.lastrowid,
                        lesson["id"],
                        lesson["revision"],
                        lesson["result"],
                        report["outcome"],
                    )
                    for lesson in report.get("applied_lessons", [])
                ),
            )
        return checksum


def incoming_head(db: sqlite3.Connection, run: str) -> int:
    return int(
        db.execute(
            "SELECT COALESCE(max(ordinal)+1,0) FROM incoming_artifacts WHERE run_id=?", (run,)
        ).fetchone()[0]
    )


def _incoming_entries(
    db: sqlite3.Connection, run: str, start: int, end: int
) -> Iterator[ArtifactEntry]:
    return _entries(
        db.execute(
            f"""SELECT {_ENTRY_COLUMNS} FROM incoming_artifacts a
            LEFT JOIN artifact_blobs b USING(sha256)
            WHERE a.run_id=? AND a.ordinal>=? AND a.ordinal<? ORDER BY a.ordinal""",
            (run, start, end),
        )
    )


def verify_original_page(db: sqlite3.Connection, reply: ArtifactPage | ArtifactDeferred) -> None:
    run = reply.run_id
    require(committed_head(db, run) >= reply.head, "Original artifact head regressed")
    if isinstance(reply, ArtifactDeferred):
        _compare_original(db, run, reply.window.start, (reply.first,))
    else:
        for _ in original_bytes(db, reply):
            pass


def stage_page(db: sqlite3.Connection, page: ArtifactPage, stream: BinaryIO) -> int:
    """Write or compare the complete page on the caller's fenced transaction."""
    run = page.run_id
    start = page.window.start
    current = incoming_head(db, run)
    require(page.head >= current, "Artifact head regressed below the committed position")
    duplicate = start < current and page.end <= current
    require(duplicate or start == current, "Artifact gap or overlapping page")
    if duplicate:
        require(
            tuple(_incoming_entries(db, run, start, page.end)) == page.entries,
            "Committed artifact page has different descriptors",
        )
    for entry in page.entries:
        descriptor = entry.descriptor
        _put_body(db, descriptor.sha256, descriptor.size, stream, existing=duplicate)
        if not duplicate:
            require(
                db.execute(
                    """INSERT INTO incoming_artifacts
                   (run_id,ordinal,path,kind,node_id,dispatch_id,document_id,sha256)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id,path) DO NOTHING""",
                    (
                        run,
                        entry.ordinal,
                        descriptor.path,
                        descriptor.kind,
                        descriptor.node_id,
                        descriptor.dispatch_id,
                        descriptor.document_id,
                        descriptor.sha256,
                    ),
                ).rowcount
                == 1,
                "Incoming artifact path already exists at another ordinal",
            )
    _end_of_stream(stream)
    return current if duplicate else page.end


def _verify_bodies(db: sqlite3.Connection, entries: tuple[ArtifactEntry, ...]) -> None:
    checked: set[str] = set()
    for entry in entries:
        descriptor = entry.descriptor
        if descriptor.sha256 in checked:
            continue
        row = db.execute(
            "SELECT rowid,length(body) FROM artifact_blobs WHERE sha256=?", (descriptor.sha256,)
        ).fetchone()
        require(
            row is not None and row[1] == descriptor.size, "Artifact body is missing or changed"
        )
        assert row is not None
        for _ in _blob_chunks(db, row[0], descriptor.sha256, descriptor.path):
            pass
        checked.add(descriptor.sha256)


def verified_incoming(db: sqlite3.Connection, run: str) -> tuple[ArtifactEntry, ...]:
    """Read private loss evidence on the authorized caller's transaction."""
    head = incoming_head(db, run)
    entries = tuple(_incoming_entries(db, run, 0, head))
    require(len(entries) == head, "Incoming artifact prefix has a gap")
    validate_entries(entries, run)
    _verify_bodies(db, entries)
    return entries


def verify_original_inventory(
    db: sqlite3.Connection, run: str, entries: tuple[ArtifactEntry, ...]
) -> None:
    """Verify the closed shared owner's exact ordered references, bodies and documents."""
    validate_entries(entries, run)
    require(closed_entries(db, run) == entries, "Sealed artifact sequence differs")
    _verify_bodies(db, entries)
    for entry in entries:
        descriptor = entry.descriptor
        if descriptor.document_id is not None:
            graph_documents.read(db, descriptor.kind, descriptor.document_id)


def closed_entries(db: sqlite3.Connection, run: str) -> tuple[ArtifactEntry, ...]:
    """Read the exact append order alongside A's sealed path inventory in one snapshot."""
    row = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run,)).fetchone()
    require(row and row[0], "Artifact source journal is not sealed")
    head = committed_head(db, run)
    entries = tuple(_original_entries(db, run, 0, head, head))
    require(len(entries) == head, "Sealed artifact sequence has a gap")
    validate_entries(entries, run)
    require(
        closed_descriptors(db, run)
        == {entry.descriptor.path: entry.descriptor for entry in entries},
        "Sealed artifact inventory differs from the original order",
    )
    return entries


def promote(
    db: sqlite3.Connection,
    run: str,
    entries: tuple[ArtifactEntry, ...],
    documents: tuple[ArtifactDocument, ...],
    tail: BinaryIO,
) -> None:
    """Promote one verified closure after I creates its destination run in this transaction.

    The staged prefix is never retransmitted. I verifies tail bytes outside the lock
    and passes the same open stream here at its original position.
    """
    require(db.in_transaction, "Artifact promotion requires the enclosing write transaction")
    validate_entries(entries, run)
    require(committed_head(db, run) == 0, "Destination run already has original artifacts")
    prefix = verified_incoming(db, run)
    require(entries[: len(prefix)] == prefix, "Closure differs from the committed artifact prefix")
    expected_documents = {
        (entry.descriptor.kind, entry.descriptor.document_id)
        for entry in entries
        if entry.descriptor.document_id is not None
    }
    supplied_documents = {(doc.kind, doc.key) for doc in documents}
    require(
        len(supplied_documents) == len(documents) and supplied_documents == expected_documents,
        "Closure artifact documents differ from the inventory",
    )
    for doc in documents:
        graph_documents.import_document(db, doc.kind, doc.key, doc.payload)
    for entry in entries[len(prefix) :]:
        descriptor = entry.descriptor
        _put_body(db, descriptor.sha256, descriptor.size, tail)
    _end_of_stream(tail)
    for entry in entries:
        require(
            _link(db, run, entry.ordinal, entry.descriptor).rowcount == 1,
            "Promoted artifact path already exists",
        )
    db.execute(
        """INSERT INTO sealed_artifacts(run_id,path,kind,node_id,dispatch_id,sha256,document_id)
           SELECT run_id,path,kind,node_id,dispatch_id,sha256,document_id
           FROM artifacts WHERE run_id=?""",
        (run,),
    )
    require(
        db.execute("DELETE FROM incoming_artifacts WHERE run_id=?", (run,)).rowcount == len(prefix),
        "Promoted artifact prefix changed",
    )
