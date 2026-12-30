"""Physical storage for new Code Review runs."""

import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from factory.database.sqlite import graph_documents
from factory.database.sqlite.adapter import (
    REVIEW_DATABASE,
    checked_sqlite_file,
    review_database_path,
)
from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA
from factory.processes.records import ProcessRun
from factory.project.profile_io import fingerprint
from factory.review.protocol.shapes import ReviewReportRef
from factory.review.report_versions import (
    ReviewClosure,
    ReviewRequest,
    origin_identity,
    require_reference,
)
from factory.review.retained_evidence import (
    BaselinePrimary,
    CommandFacts,
    OriginalStage,
    command_facts,
    original_stages,
    transition_evidence,
    verify_baseline_primary,
    verify_command_evidence,
)
from factory.review.rule_package import pinned_policy
from factory.runtime.workflow_core import Invalid, graph_identity, require

DATABASE = REVIEW_DATABASE
database_path = review_database_path


@contextmanager
def database(
    root: Path, *, create: bool = False, write: bool = False
) -> Iterator[sqlite3.Connection]:
    path = database_path(root)
    mode = "rwc" if create else "rw" if write else "ro"
    try:
        preflight_recovery(path, REVIEW_SCHEMA, "Code Review database", 5)
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            require(path.is_file(), "Code Review database is missing; restore it before resuming")
        with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            check_layout(db, REVIEW_SCHEMA, "Code Review database", initialize=create)
            if db.in_transaction:
                db.commit()
            yield db
    except sqlite3.Error as exc:
        raise Invalid(f"Code Review database: {exc}") from exc


class _CutRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ReviewTransition(_CutRecord):
    revision: int = Field(gt=0)
    request_id: str
    command: str
    event: str
    result_id: str
    state_id: str


class ReviewPublication(_CutRecord):
    reference: ReviewReportRef
    revision: int = Field(gt=0)


class ReviewCut(_CutRecord):
    parent: str
    review_id: str
    subject_id: str
    definitions_id: str
    handlers_id: str
    publications: list[ReviewPublication]
    reconciliation: ReviewClosure | None
    transitions: list[ReviewTransition]
    command_evidence: dict[str, str]


def _at_revision(db: sqlite3.Connection, cut: ReviewCut, row: ReviewTransition) -> ProcessRun:
    from factory.database.sqlite.sqlite_process_repository import decode_run

    return decode_run(
        db,
        (
            cut.review_id,
            "code-review",
            cut.subject_id,
            cut.definitions_id,
            cut.handlers_id,
            row.state_id,
            row.revision,
        ),
    )


def _check_origin(run: ProcessRun, expected: ReviewRequest) -> None:
    policy = pinned_policy(run)
    require(
        origin_identity(run) == expected.origin
        and run.subject.get("manifest", {}).get("snapshot_id") == expected.snapshot
        and run.subject.get("workspace") == expected.workspace
        and (
            run.subject.get("implement_parent") == expected.parent
            if expected.managed
            else run.subject.get("implement_parent") is None
        ),
        "Review parent, candidate, definitions or accepted policy differs",
    )
    require(
        isinstance(policy.get("id"), str)
        and policy["id"]
        == fingerprint({key: value for key, value in policy.items() if key != "id"}),
        "Review rule policy identity differs",
    )


def _prefix(
    db: sqlite3.Connection,
    cut: ReviewCut,
    expected: ReviewRequest,
    transitions: Iterable[ReviewTransition],
    *,
    inspect_transition: Callable[[ReviewTransition], None] | None = None,
) -> tuple[
    list[ReviewTransition],
    list[ReviewPublication],
    list[dict[str, Any]],
    dict[str, BaselinePrimary],
]:
    from factory.database.port import process_work

    history: list[ReviewTransition] = []
    publications = []
    commands = []
    primaries: dict[str, BaselinePrimary] = {}
    previous: list[str] = []
    requests: set[str] = set()
    remaining = {ref["version"]: ref for ref in expected.reports}
    pending = expected.closure
    before: CommandFacts = {}
    for row in transitions:
        if inspect_transition is not None:
            inspect_transition(row)
        require(
            row.revision == len(history) + 1 and row.request_id not in requests,
            "Missing or repeated Review transition in the accepted prefix",
        )
        requests.add(row.request_id)
        history.append(row)
        run = _at_revision(db, cut, row)
        result = graph_documents.read(db, "process-result", row.result_id)
        require(isinstance(result, dict), "Invalid Review transition receipt")
        assert isinstance(result, dict)
        if len(history) == 1:
            _check_origin(run, expected)
        final = run.state.facts.get("final", [])
        published = [graph_identity(item) for item in final]
        require(
            published[: len(previous)] == previous and len(published) <= len(previous) + 1,
            "Review publication history changed or has an ambiguous boundary",
        )
        if len(published) > len(previous):
            if reference := remaining.pop(len(published), None):
                report = require_reference(run, reference)
                require(
                    report.get("rules_policy_id") == pinned_policy(run)["id"],
                    "Review publication policy differs from the accepted policy",
                )
                publications.append(ReviewPublication(reference=reference, revision=row.revision))
        previous = published
        current = command_facts(run.state)
        receipt, primary = transition_evidence(
            run, before, current, row.event, row.request_id, row.command, result
        )
        if receipt is not None:
            commands.append(receipt)
        if primary is not None:
            key = result["baseline_stage_id"]
            require(key not in primaries, "Repeated Review baseline primary")
            primaries[key] = primary
        if pending is not None and row.revision == pending.revision:
            require(
                row.state_id == pending.state_id
                and run.state.terminal == pending.terminal
                and not process_work(run),
                "Managed Review reconciliation differs from its terminal transition",
            )
            if pending.terminal == "cancelled":
                require(
                    row.event == "cancel"
                    and result.get("terminal") == "cancelled"
                    and all(
                        isinstance(result.get(field), str)
                        and bool(result[field].strip())
                        and result[field] == run.state.facts.get(field)
                        for field in ("reason", "cancelled_by")
                    ),
                    "Managed Review cancellation evidence differs",
                )
            pending = None
        before = current
        if not remaining and pending is None:
            break
    require(not remaining and pending is None and bool(history), "Missing accepted Review boundary")
    return history, publications, commands, primaries


def _documents(cut: ReviewCut) -> Iterator[tuple[str, str]]:
    yield "process-subject", cut.subject_id
    yield "process-definitions", cut.definitions_id
    yield "process-handlers", cut.handlers_id
    for row in cut.transitions:
        yield "process-state", row.state_id
        yield "process-result", row.result_id
    for key in cut.command_evidence.values():
        yield "review-command-evidence", key


def _copy_documents(
    source: sqlite3.Connection, target: sqlite3.Connection, documents: Iterable[tuple[str, str]]
) -> None:
    if source is target:
        return
    for kind, key in dict.fromkeys(documents):
        row = source.execute(
            "SELECT payload FROM graph_documents WHERE id=? AND kind=?", (key, kind)
        ).fetchone()
        require(row is not None, "Missing document in Review cut")
        assert row is not None
        graph_documents.import_document(target, kind, key, row[0])


def verify_not_started(db: sqlite3.Connection, children: Collection[str]) -> None:
    for child in children:
        require(
            db.execute("SELECT 1 FROM process_runs WHERE run_id=?", (child,)).fetchone() is None,
            "Review not_started proof conflicts with an existing child",
        )


def _review_transitions(
    source: sqlite3.Connection,
    child: str,
    head: int,
    reserve_metadata: Callable[[int], None] | None,
) -> Iterator[ReviewTransition]:
    for revision, size in source.execute(
        """SELECT revision,metadata_bytes FROM process_transitions
           WHERE run_id=? AND revision<=? ORDER BY revision""",
        (child, head),
    ):
        if reserve_metadata is not None:
            reserve_metadata(size)
        request, command, event, result, state = source.execute(
            """SELECT request_id,command,event,result_id,state_id FROM process_transitions
               WHERE run_id=? AND revision=?""",
            (child, revision),
        ).fetchone()
        yield ReviewTransition(
            revision=revision,
            request_id=request,
            command=command,
            event=event,
            result_id=result,
            state_id=state,
        )


def capture_cuts(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    requests: Mapping[str, ReviewRequest],
    not_started: Collection[str],
    capture_commands: Callable[
        [list[dict[str, Any]], Mapping[str, BaselinePrimary]], dict[str, Any]
    ],
    *,
    reserve_metadata: Callable[[int], None] | None = None,
    inspect_document: Callable[[str, str], None] | None = None,
    inspect_transition: Callable[[ReviewTransition], None] | None = None,
) -> dict[str, str]:
    """Verify one source snapshot and write its cuts in the caller's target transaction.

    A stationary project store can use one connection for both arguments.
    """
    require(source.in_transaction and target.in_transaction, "Review cuts require a transaction")
    verify_not_started(source, not_started)
    ids = {}
    for child, expected in sorted(requests.items()):
        header = source.execute(
            """SELECT revision,metadata_bytes FROM process_runs
               WHERE run_id=? AND process='code-review'""",
            (child,),
        ).fetchone()
        require(header is not None, "Missing linked Code Review record")
        assert header is not None
        head, size = header
        if reserve_metadata is not None:
            reserve_metadata(size)
        subject, definitions, handlers = source.execute(
            """SELECT subject_id,definitions_id,handlers_id FROM process_runs
               WHERE run_id=? AND process='code-review'""",
            (child,),
        ).fetchone()
        cut = ReviewCut(
            parent=expected.parent,
            review_id=child,
            subject_id=subject,
            definitions_id=definitions,
            handlers_id=handlers,
            publications=[],
            reconciliation=expected.closure,
            transitions=[],
            command_evidence={},
        )
        if inspect_document is not None:
            for kind, key in _documents(cut):
                inspect_document(kind, key)
        cut.transitions, cut.publications, commands, primaries = _prefix(
            source,
            cut,
            expected,
            _review_transitions(source, child, head, reserve_metadata),
            inspect_transition=inspect_transition,
        )
        _copy_documents(source, target, _documents(cut))
        originals = original_stages(commands)
        captured = capture_commands(commands, primaries)
        _verify_originals(captured, originals, primaries)
        for execution, value in captured.items():
            cut.command_evidence[execution] = graph_documents.write(
                target, "review-command-evidence", value
            )
        ids[child] = graph_documents.write(target, "review-cut", cut.model_dump())
    return ids


def read_cut(
    db: sqlite3.Connection,
    review_id: str,
    cut_id: str,
    expected: ReviewRequest,
) -> ReviewCut:
    cut, _ = read_cut_evidence(db, review_id, cut_id, expected)
    return cut


def read_cut_evidence(
    db: sqlite3.Connection,
    review_id: str,
    cut_id: str,
    expected: ReviewRequest,
) -> tuple[ReviewCut, dict[str, OriginalStage]]:
    """Read a verified cut and its original physical stages in one prefix validation."""
    require(db.in_transaction, "Review cut requires a stable read transaction")
    cut = ReviewCut.model_validate(graph_documents.read(db, "review-cut", cut_id))
    require(
        cut.review_id == review_id
        and cut.parent == expected.parent
        and cut.reconciliation == expected.closure,
        "Review cut differs from the accepted parent or reconciliation",
    )
    history, publications, commands, primaries = _prefix(db, cut, expected, cut.transitions)
    require(
        history == cut.transitions and publications == cut.publications,
        "Review cut differs from the required publication and reconciliation prefix",
    )
    originals = original_stages(commands)
    require(
        (originals.keys() | primaries.keys()) == cut.command_evidence.keys(),
        "Missing Review command evidence",
    )
    _verify_originals(
        {
            execution: graph_documents.read(db, "review-command-evidence", key)
            for execution, key in cut.command_evidence.items()
        },
        originals,
        primaries,
    )
    return cut, originals


def _verify_originals(
    retained: Mapping[str, object],
    originals: Mapping[str, OriginalStage],
    primaries: Mapping[str, BaselinePrimary],
) -> None:
    require(
        not (originals.keys() & primaries.keys())
        and (originals.keys() | primaries.keys()) == retained.keys(),
        "Missing or conflicting Review command originals",
    )
    for execution, original in originals.items():
        verify_command_evidence(original, retained[execution])
    for execution, primary in primaries.items():
        verify_baseline_primary(primary, retained[execution])


def read_boundary(db: sqlite3.Connection, cut: ReviewCut) -> ProcessRun:
    return _at_revision(db, cut, cut.transitions[-1])


def read_publication(
    db: sqlite3.Connection, cut: ReviewCut, reference: ReviewReportRef
) -> tuple[ProcessRun, dict[str, Any]]:
    """Read from the report's own transition, even if the cut has a later closure."""
    for publication in cut.publications:
        if publication.reference == reference:
            run = _at_revision(db, cut, cut.transitions[publication.revision - 1])
            return run, require_reference(run, reference)
    raise Invalid("Review reference is outside the verified cut")


def cut_ids(db: sqlite3.Connection) -> dict[str, str]:
    """Discover cuts in a single-parent transport file, never in a shared project store."""
    require(db.in_transaction, "Review cut requires a stable read transaction")
    found = {}
    selected = set()
    for (key,) in db.execute("SELECT id FROM graph_documents WHERE kind='review-cut'"):
        cut = ReviewCut.model_validate(graph_documents.read(db, "review-cut", key))
        require(cut.review_id not in found, "Duplicate linked Review cut")
        found[cut.review_id] = key
        selected.add(("review-cut", key))
        selected.update(_documents(cut))
    require(
        db.execute(
            "SELECT 1 FROM process_runs UNION ALL SELECT 1 FROM process_transitions LIMIT 1"
        ).fetchone()
        is None,
        "Review transfer contains a live process",
    )
    require(
        selected == set(db.execute("SELECT kind,id FROM graph_documents")),
        "Review transfer has missing or unrelated documents",
    )
    return found


def transfer_cuts(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    requests: Mapping[str, ReviewRequest],
    ids: Mapping[str, str],
) -> None:
    """Verify exact requested cuts and copy their original documents atomically."""
    require(source.in_transaction and target.in_transaction, "Review cuts require a transaction")
    require(requests.keys() == ids.keys(), "Missing or unrelated linked Review cut")
    for child, expected in requests.items():
        key = ids[child]
        cut = read_cut(source, child, key, expected)
        _copy_documents(source, target, (*_documents(cut), ("review-cut", key)))


def project_cuts(
    source: Path,
    target: Path,
    requests: Mapping[str, ReviewRequest],
    not_started: Collection[str],
    capture_commands: Callable[
        [list[dict[str, Any]], Mapping[str, BaselinePrimary]], dict[str, Any]
    ],
) -> None:
    """Build a detached transfer containing only verified linked Review documents."""
    require(checked_sqlite_file(source).is_file(), "Code Review database is missing")
    preflight_recovery(source, REVIEW_SCHEMA, "Code Review source", 5)
    checked_sqlite_file(target)
    target.touch(mode=0o600, exist_ok=False)
    try:
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
            closing(sqlite3.connect(target)) as db,
            db,
        ):
            original.execute("BEGIN")
            check_layout(original, REVIEW_SCHEMA, "Code Review source")
            check_layout(db, REVIEW_SCHEMA, "Code Review projection", initialize=True)
            if db.in_transaction:
                db.commit()
            db.execute("BEGIN IMMEDIATE")
            capture_cuts(original, db, requests, not_started, capture_commands)
    except BaseException:
        target.unlink()
        raise
