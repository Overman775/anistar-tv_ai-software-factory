"""Exact, bounded transfer of a sealed inventory, including zero-byte originals."""

from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite import artifacts, workflow_db
from factory.isolated_runs import history, receiver_lifecycle, receiver_transfer
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_BYTES,
    COLLECT_HEADER_BYTES,
    COLLECT_OUTPUT,
    ClosedJournal,
    CollectedArtifacts,
    CollectReceipt,
    CollectRequest,
    decode_collect,
)
from factory.isolated_runs.environment import read_collect_header
from factory.runtime.history.artifact_ref import (
    ARTIFACT_PAGE_BYTES,
    Artifact,
    ArtifactEntry,
    ArtifactRange,
    Descriptor,
)
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture

RUN = "run-000000000001"


def _entry(i: int, size: int = 0) -> ArtifactEntry:
    path = f".factory/memory/history/{RUN}/{i:05}/file"
    return ArtifactEntry(i, Descriptor(path, "check-evidence", None, None, digest(b""), None, size))


@pytest.mark.level("unit")
def test_closed_range_limits_preserve_empty_positions_and_stream_oversize_alone() -> None:
    cap = ARTIFACT_PAGE_BYTES
    sizes = [0] * 32 + [cap + 1, 0, cap, 0, 1]
    entries = tuple(_entry(i, n) for i, n in enumerate(sizes))
    start = 0
    for expected in (
        ArtifactRange(0, 32, 32, 1),
        ArtifactRange(32, 33, 1, cap + 1),
        ArtifactRange(33, 36, 3, cap),
        ArtifactRange(36, 37, 1, 1),
    ):
        group = history._terminal_group(entries, start)
        assert history._terminal_window(group) == expected
        expected.validate_closed()
        start = expected.until
    for bad in (ArtifactRange(0, 33, 33), ArtifactRange(0, 2, 1), ArtifactRange(0, 2, 2, cap + 1)):
        with pytest.raises(Invalid, match="range or budget"):
            bad.validate_closed()


@pytest.mark.level("unit")
def test_terminal_group_bounds_both_metadata_rows_and_escaped_json() -> None:
    def long_entry(i: int, quotes: int) -> ArtifactEntry:
        item = _entry(i)
        prefix = item.descriptor.path.removesuffix("file")
        # 4018 path bytes + 14 kind + 64 digest. Two rows per item, 32 items = 256 KiB.
        path = prefix + ('"' * quotes).ljust(4018 - len(prefix), "x")
        assert len(path) == 4018
        return ArtifactEntry(i, replace(item.descriptor, path=path))

    def header_size(group: tuple[ArtifactEntry, ...]) -> int:
        header = CollectedArtifacts(request="0" * 64, head=32, entries=group, deferred=False)
        return len(header.model_dump_json().encode())

    base = tuple(long_entry(i, 0) for i in range(32))
    quotes, extra = divmod(COLLECT_HEADER_BYTES - header_size(base), 32)
    exact = tuple(long_entry(i, quotes + (i < extra)) for i in range(32))
    assert header_size(exact) == COLLECT_HEADER_BYTES
    assert history._terminal_group(exact, 0) == exact
    escaped = (*exact[:-1], long_entry(31, quotes + 1))
    assert header_size(escaped) == COLLECT_HEADER_BYTES + 1
    assert history._terminal_group(escaped, 0) == escaped[:-1]
    longer = (*base[:-1], replace(base[-1], descriptor=replace(base[-1].descriptor, node_id="я")))
    assert header_size(longer) < COLLECT_HEADER_BYTES
    assert history._terminal_group(longer, 0) == longer[:-1]


@pytest.mark.level("integration")
def test_closed_group_checks_every_sealed_entry_before_accepting_bodies(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run = fixture.init()["run_id"]
    directory = tmp_path / "control"
    directory.mkdir(mode=0o700)
    binding = Binding(
        run_id=run,
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="sealed range",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    for index, body in enumerate((b"ab", b"c", b"")):
        fixture.ledger.runs.store_artifact(
            fixture.root,
            run,
            Artifact(f".factory/memory/history/{run}/{index}", "attachment", body),
        )
    stopped = receiver_lifecycle.stop(directory, "fixture ceased")
    closure = CollectRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id=run), resource_id=str(fixture.root)
        ),
        profile_id=None,
        collection=None,
        request_id="1" * 32,
        purpose="closure",
        result=stopped.result,
    )
    receiver_transfer.collect(directory, closure)
    output = directory / COLLECT_OUTPUT
    with output.open("rb") as journal_file:
        journal = decode_collect(
            ClosedJournal,
            read_collect_header(journal_file, CLOSED_JOURNAL_BYTES),
            CLOSED_JOURNAL_BYTES,
        )
    window = ArtifactRange(0, 3, 3, 3)
    query = CollectRequest(
        source=closure.source,
        profile_id=None,
        collection=None,
        request_id="2" * 32,
        purpose="artifacts",
        window=window,
        result=stopped.result,
        seal=journal.seal,
    )
    receipt = receiver_transfer.collect(directory, query)
    raw = output.read_bytes()
    with BytesIO(raw) as stream:
        assert history._verify_terminal_page(stream, query, receipt, journal) == 3
        assert stream.read() == b"abc"
    for budget in (2, 4):
        with pytest.raises(Invalid, match="byte limit"):
            receiver_transfer.collect(
                directory, query.model_copy(update={"window": replace(window, byte_limit=budget)})
            )
        assert output.read_bytes() == raw

    # A short live page would be legal. All the bytes still match when the empty last entry is gone.
    def check_reply(entries: tuple[ArtifactEntry, ...], head: int, payload: bytes) -> None:
        header = (
            CollectedArtifacts(request=query.identity, head=head, entries=entries, deferred=False)
            .model_dump_json()
            .encode()
        )
        data = len(header).to_bytes(4) + header + payload
        changed = CollectReceipt(request=query.identity, sha256=digest(data), size=len(data))
        history._verify_terminal_page(BytesIO(data), query, changed, journal)

    head = len(journal.entries)
    with pytest.raises(Invalid, match="sealed inventory"):
        check_reply(journal.entries[:2], head, b"abc")
    with pytest.raises(Invalid, match="sealed inventory"):
        check_reply(journal.entries[:3], head + 1, b"abc")
    with pytest.raises(Invalid, match="digest mismatch"):
        check_reply(journal.entries[:3], head, b"abd")

    with workflow_db.database(fixture.root) as db:
        db.execute("BEGIN")
        last = journal.entries[2].descriptor.path

        def read_page(limit: int) -> None:
            artifacts.collect_closed_artifact(
                db,
                run,
                window,
                journal.seal,
                metadata_limit=limit,
                run_metadata_limit=CLOSED_JOURNAL_BYTES,
            )

        (cost,) = db.execute(
            """SELECT sum(a.metadata_bytes+s.metadata_bytes) FROM artifacts a
            JOIN sealed_artifacts s USING(run_id,path) WHERE a.run_id=? AND a.ordinal<3""",
            (run,),
        ).fetchone()
        read_page(cost)
        with patch.object(artifacts, "collect", side_effect=AssertionError("loaded descriptors")):
            with pytest.raises(Invalid, match="metadata is missing or exceeds"):
                read_page(cost - 1)
        db.execute("UPDATE sealed_artifacts SET kind='usage' WHERE path=?", (last,))
        with pytest.raises(Invalid, match="sealed reference"):
            read_page(cost)
        db.execute("DELETE FROM sealed_artifacts WHERE path=?", (last,))
        with pytest.raises(Invalid, match="metadata is missing or exceeds"):
            read_page(cost)
        db.rollback()
