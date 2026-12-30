"""Publish and verify a portable package of one accepted Control result."""

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import NonNegativeInt, model_validator

from factory.database.sqlite import graph_documents, isolated_run_history, review_db, workflow_db
from factory.database.sqlite.isolated_run_registry import _require_run
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.sqlite_result_receipt import bound_result
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA
from factory.isolated_runs.archive_files import (
    ArchiveFiles,
    BeforeStartEvidence,
    JournalEvidence,
    LostEvidence,
    ReceiptGap,
    ReceiptGit,
    ResultReceipt,
    archive_digest,
)
from factory.isolated_runs.contracts import CLOSED_JOURNAL_BYTES, SHA256, Record, Run
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchive,
    PrivateGitBase,
    RetainedGit,
    export_retained_git,
    verify_owner_git_base,
    verify_portable_git,
)
from factory.isolated_runs.history import _base_only, _git_scope, read_closed_journal, ready_result
from factory.isolated_runs.run_logs import CommandLog
from factory.processes.publication import move_new
from factory.review.report_versions import ReviewRequest, evidence_requests
from factory.runtime.workflow_core import Invalid, graph_identity, relative, require

_WORKFLOW: Final = "workflow.sqlite3"
_REVIEW: Final = "review.sqlite3"
_MANIFEST = "manifest.json"


class ExportDocument(Record):
    id: SHA256
    kind: Literal["run-diagnostic"]
    value: CommandLog


class ExportMember(Record):
    name: Literal["workflow.sqlite3", "review.sqlite3", "result.bundle"]
    size: NonNegativeInt
    sha256: SHA256


class ExportManifest(Record):
    kind: Literal["factory-run-export"] = "factory-run-export"
    format: Literal[1] = 1
    result_id: SHA256
    receipt: ResultReceipt
    documents: tuple[ExportDocument, ...]
    members: tuple[ExportMember, ...]

    @model_validator(mode="after")
    def verify_identity(self) -> Self:
        receipt = self.receipt
        require(receipt.result_id == self.result_id, "Portable result identity differs")
        _verify_limited_receipt(receipt)
        expected = set()
        if isinstance(receipt.evidence, JournalEvidence):
            expected.add(_WORKFLOW)
        if receipt.reviews:
            expected.add(_REVIEW)
        if isinstance(receipt.git, ReceiptGit):
            expected.add(BUNDLE_NAME)
        require(
            [member.name for member in self.members] == sorted(expected),
            "Unexpected portable result members",
        )
        keys = [document.id for document in self.documents]
        require(
            keys == ([receipt.diagnostic_id] if receipt.diagnostic_id is not None else []),
            "Unexpected portable diagnostic documents",
        )
        for document in self.documents:
            require(
                document.value.run_id == receipt.owner.run_id
                and graph_identity([document.kind, document.value.model_dump(mode="json")])
                == document.id,
                "Portable diagnostic identity differs",
            )
        return self


@contextmanager
def _database(path: Path, schema: str, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    if create:
        path.touch(mode=0o600, exist_ok=False)
    mode = "rw" if create else "ro&immutable=1"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        check_layout(db, schema, path.name, initialize=create)
        if not create:
            require(
                db.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                "Invalid portable SQLite pages",
            )
        if not db.in_transaction:
            db.execute("BEGIN")
        yield db


def _review_requests(receipt: ResultReceipt, db: sqlite3.Connection) -> dict[str, ReviewRequest]:
    run_id = receipt.owner.run_id
    isolated_run_history.check_source_metadata(db, run_id)
    item, evidence, checks = read_closed_journal(db, run_id, receipt.result)
    require(
        (evidence, checks) == (receipt.evidence, receipt.checks)
        and item.state["origin"] == "managed"
        and item.state["config"]["_project"]["data"]["id"] == receipt.owner.project_id,
        "Portable journal differs from the accepted receipt",
    )
    requests, _ = evidence_requests(item.state)
    require(
        requests.keys() == {review.review_id for review in receipt.reviews},
        "Portable journal has missing or unrelated Review cuts",
    )
    for review in receipt.reviews:
        require(
            requests[review.review_id].reports == review.reports,
            "Portable Review references differ from the journal",
        )
    return requests


def _workflow_members(db: sqlite3.Connection, receipt: ResultReceipt) -> None:
    require(
        db.execute(
            "SELECT run_id,origin,current,otlp_eligible,accepted_collection FROM runs"
        ).fetchall()
        == [(receipt.owner.run_id, "managed", 0, 0, None)],
        "Portable workflow must contain exactly one inactive managed journal",
    )
    # Owned rows in these tables are bound by the seal and by foreign keys.
    sealed_tables = {
        "runs",
        "workflow_definitions",
        "sealed_artifacts",
        "graph_steps",
        "graph_edges",
        "graph_attempts",
        "graph_collections",
        "graph_records",
        "graph_fields",
        "artifacts",
        "packet_deliveries",
        "lesson_searches",
        "lesson_hits",
        "lesson_search_evidence",
        "report_lessons",
        "graph_documents",
        "artifact_blobs",
    }
    require(
        db.execute("PRAGMA foreign_key_check").fetchone() is None,
        "Portable workflow contains dangling ownership",
    )
    with closing(sqlite3.connect(":memory:")) as empty:
        check_layout(empty, SCHEMA, "empty portable workflow", initialize=True)
        for name, table_type in db.execute(
            "SELECT name,type FROM pragma_table_list WHERE schema='main' AND name NOT GLOB 'sqlite_*'"
        ):
            if name in sealed_tables or table_type == "view":
                continue
            query = f'SELECT * FROM "{name}"'
            reference = empty.execute(query).fetchall() if table_type == "shadow" else []
            rows = db.execute(query).fetchmany(len(reference) + 1)
            require(rows == reference, f"Unrelated portable workflow rows: {name}")
    require(
        db.execute("SELECT 1 FROM lesson_searches WHERE run_id IS NULL LIMIT 1").fetchone() is None,
        "Unrelated portable lesson search",
    )
    for table, address, members in (
        (
            "graph_documents",
            "id",
            "SELECT document_id FROM artifacts WHERE document_id IS NOT NULL "
            "UNION SELECT teacher_seed_id FROM runs WHERE teacher_seed_id IS NOT NULL",
        ),
        ("artifact_blobs", "sha256", "SELECT sha256 FROM artifacts"),
    ):
        require(
            db.execute(f"SELECT {address} FROM {table} EXCEPT SELECT * FROM ({members})").fetchone()
            is None,
            f"Unreachable portable workflow content: {table}",
        )


def _verify_sqlite_extent(path: Path, size: int) -> None:
    with path.open("rb") as source:
        header = source.read(100)
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    pages = int.from_bytes(header[28:32], "big")
    require(
        len(header) == 100
        and header.startswith(b"SQLite format 3\0")
        and header[18:20] == b"\x01\x01"
        and header[24:28] == header[92:96]
        and 512 <= page_size <= 65536
        and page_size.bit_count() == 1
        and pages > 0
        and page_size * pages == size,
        "Invalid portable SQLite image extent",
    )


def _verify_members(directory: Path, manifest: ExportManifest) -> None:
    receipt = manifest.receipt
    if isinstance(receipt.evidence, JournalEvidence):
        with (
            _public_failure("Portable workflow verification failed"),
            _database(directory / _WORKFLOW, SCHEMA) as db,
        ):
            _workflow_members(db, receipt)
            requests = _review_requests(receipt, db)
        if requests:
            with (
                _public_failure("Portable Review verification failed"),
                _database(directory / _REVIEW, REVIEW_SCHEMA) as db,
            ):
                expected = {review.review_id: review.cut_id for review in receipt.reviews}
                require(review_db.cut_ids(db) == expected, "Unexpected portable Review cuts")
                for review in receipt.reviews:
                    review_db.read_cut(
                        db, review.review_id, review.cut_id, requests[review.review_id]
                    )
    if isinstance(receipt.git, ReceiptGit):
        git = receipt.git
        bundle = next(member for member in manifest.members if member.name == BUNDLE_NAME)
        private = receipt.private_start
        with _public_failure("Portable Git verification failed"):
            verify_portable_git(
                directory / BUNDLE_NAME,
                GitArchive(
                    git.base,
                    git.head,
                    git.tree,
                    bundle.sha256,
                    receipt.result.accepted_sha,
                    PrivateGitBase(private.original_head, private.start_tree) if private else None,
                ),
                base_only=_base_only(receipt.result, receipt.evidence),
            )


def verify_export(directory: Path, run_id: str, *, result_id: str | None = None) -> ExportManifest:
    """Open the package standalone, without a checkout, Control or a live Review store."""
    try:
        with tempfile.TemporaryDirectory(prefix="factory-verify-export-") as work:
            staging = Path(work)
            with ArchiveFiles(directory) as inputs:
                require(
                    inputs.stat(_MANIFEST).st_size <= CLOSED_JOURNAL_BYTES,
                    "Portable manifest exceeds its size limit",
                )
                inputs.copy(_MANIFEST, staging / _MANIFEST)
                raw = (staging / _MANIFEST).read_bytes()
                # Require both discriminators on disk even though constructors have defaults.
                with _public_failure("Invalid portable manifest JSON"):
                    value = json.loads(
                        raw,
                        object_pairs_hook=graph_documents._object,
                        parse_constant=graph_documents._reject_constant,
                    )
                require(
                    isinstance(value, dict)
                    and value.get("kind") == "factory-run-export"
                    and type(value.get("format")) is int
                    and value["format"] == 1,
                    "Unsupported portable result format",
                )
                with _public_failure("Invalid portable manifest receipt or inventory"):
                    manifest = ExportManifest.model_validate_json(raw)
                require(
                    manifest.receipt.owner.run_id == run_id
                    and (result_id is None or result_id == manifest.result_id),
                    "Portable result belongs to another run or result",
                )
                names = {_MANIFEST, *(member.name for member in manifest.members)}
                require(inputs.names() == names, "Unexpected portable directory members")
                for member in manifest.members:
                    path = staging / member.name
                    require(
                        inputs.stat(member.name).st_size == member.size,
                        f"Portable file size differs: {member.name}",
                    )
                    inputs.copy(member.name, path)
                    require(
                        path.stat().st_size == member.size
                        and archive_digest(path) == member.sha256,
                        f"Portable file checksum differs: {member.name}",
                    )
                    if member.name in {_WORKFLOW, _REVIEW}:
                        _verify_sqlite_extent(path, member.size)
                require(inputs.names() == names, "Portable directory membership changed")
            _verify_members(staging, manifest)
            return manifest
    except OSError:
        raise Invalid("Portable package files could not be read") from None


def _write_git(root: Path, run: Run, receipt: ResultReceipt, directory: Path) -> None:
    if not isinstance(receipt.git, ReceiptGit):
        return
    git = receipt.git
    private = receipt.private_start
    base_tree = verify_owner_git_base(
        root, git.base, tree_sha=private.start_tree if private else None
    )
    scope, excluded = _git_scope(run, base_only=_base_only(receipt.result, receipt.evidence))
    export_retained_git(
        root,
        run.id,
        RetainedGit(
            git.base,
            base_tree,
            git.head,
            git.tree,
            receipt.result.accepted_sha,
            PrivateGitBase(private.original_head, private.start_tree) if private else None,
        ),
        directory / BUNDLE_NAME,
        scope=scope,
        excluded=excluded,
    )


def _assemble(root: Path, run_id: str, directory: Path) -> ExportManifest:
    source_path = workflow_db.database_path(root, control=True)
    with workflow_db.read_only(), workflow_db.database(root, control=True) as source:
        source.execute("BEGIN")
        run = _require_run(source, run_id)
        result_id = run.result_id
        require(result_id is not None, "Run has no accepted result receipt")
        assert result_id is not None
        receipt = bound_result(source, run, result_id)
        # Loss is already proven by the accepted receipt. Private staging rows may disappear.
        if not isinstance(receipt.evidence, LostEvidence):
            ready_result(root, run_id, result_id=result_id)
        documents: tuple[ExportDocument, ...] = ()
        if receipt.diagnostic_id is not None:
            documents = (
                ExportDocument(
                    id=receipt.diagnostic_id,
                    kind="run-diagnostic",
                    value=CommandLog.model_validate(
                        graph_documents.read(source, "run-diagnostic", receipt.diagnostic_id)
                    ),
                ),
            )
        if isinstance(receipt.evidence, JournalEvidence):
            requests = _review_requests(receipt, source)
            with _database(directory / _WORKFLOW, SCHEMA, create=True) as db:
                isolated_run_history.export_journal(source, db, source_path, run_id)
            if requests:
                with (
                    review_db.database(root) as original,
                    _database(directory / _REVIEW, REVIEW_SCHEMA, create=True) as db,
                ):
                    original.execute("BEGIN")
                    ids = {review.review_id: review.cut_id for review in receipt.reviews}
                    review_db.transfer_cuts(original, db, requests, ids)
    _write_git(root, run, receipt, directory)
    members = []
    names: tuple[Literal["review.sqlite3", "result.bundle", "workflow.sqlite3"], ...] = (
        BUNDLE_NAME,
        _REVIEW,
        _WORKFLOW,
    )
    for name in names:
        path = directory / name
        if path.is_file():
            members.append(
                ExportMember(name=name, size=path.stat().st_size, sha256=archive_digest(path))
            )
    return ExportManifest(
        result_id=result_id, receipt=receipt, documents=documents, members=tuple(members)
    )


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def export_result(root: Path, run_id: str, output: Path) -> ExportManifest:
    """Publish a complete verified package into a previously nonexistent directory."""
    try:
        output = output.absolute()
        with _public_failure("Invalid portable destination path"):
            relative(Path(output.anchor), output.relative_to(output.anchor).as_posix())
        parent = output.parent.resolve(strict=True)
        output = parent / output.name
        require(
            not output.exists() and not output.is_symlink(), "Portable destination already exists"
        )
        with tempfile.TemporaryDirectory(prefix=".factory-run-export-", dir=parent) as temporary:
            directory = Path(temporary) / "package"
            directory.mkdir(mode=0o700)
            with _public_failure("Portable export source verification failed"):
                manifest = _assemble(root, run_id, directory)
            with (directory / _MANIFEST).open("xb") as file:
                file.write(manifest.model_dump_json(indent=2).encode() + b"\n")
            verify_export(directory, run_id, result_id=manifest.result_id)
            for path in directory.iterdir():
                path.chmod(0o600)
                _sync(path)
            _sync(directory)
            try:
                move_new(directory, output)
            except FileExistsError:
                raise Invalid("Portable destination already exists") from None
            _sync(parent)
            return manifest
    except OSError:
        raise Invalid("Portable result could not be published") from None


def _verify_limited_receipt(receipt: ResultReceipt) -> None:
    evidence = receipt.evidence
    if isinstance(evidence, BeforeStartEvidence):
        authority = graph_identity(
            [
                receipt.owner.model_dump(mode="json"),
                receipt.input.model_dump(mode="json"),
                "before-start",
            ]
        )
        require(evidence.proof.authority_id == authority, "Invalid before-start authority proof")
        require(
            receipt.missing == (ReceiptGap(kind="journal", reason="Workflow was not started"),),
            "Invalid before-start gaps",
        )
    elif isinstance(evidence, LostEvidence):
        reason = evidence.proof.reason
        require(receipt.result.reason == reason, "Invalid loss proof reason")
        require(
            receipt.missing
            == (
                ReceiptGap(kind="journal", reason=reason),
                ReceiptGap(kind="git", reason=reason),
                ReceiptGap(kind="events", reason=reason),
            ),
            "Invalid loss gaps",
        )


@contextmanager
def _public_failure(message: str) -> Iterator[None]:
    try:
        yield
    except OSError, sqlite3.Error, ValueError, RecursionError, OverflowError:
        raise Invalid(message) from None
