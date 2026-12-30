"""Check receipt and relay behavior after a lost remote command response."""

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from contextlib import chdir, closing, nullcontext, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from pydantic import BaseModel

from factory.contracts.admission import WorkerBinding, WorkerConfirmation, WorkerScope, WorkerTicket
from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_state,
    isolated_run_history,
    review_db,
    sqlite_lesson_trace_repository,
    sqlite_process_repository,
    workflow_db,
)
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import use_environment
from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_path
from factory.isolated_runs import (
    contracts as collect_contracts,
)
from factory.isolated_runs import (
    history,
    receiver,
    receiver_commands,
    receiver_driver,
    receiver_lifecycle,
    receiver_prepare,
    receiver_read,
    receiver_records,
    receiver_transfer,
)
from factory.isolated_runs.binding import CONTROL, Binding, Lease, read_binding, worker_ticket
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_BYTES,
    CLOSED_JOURNAL_DEPTH,
    CLOSED_JOURNAL_MEMBERS,
    COLLECT_OUTPUT,
    COLLECT_REQUEST_BYTES,
    ClosedJournal,
    ClosedReadBudget,
    CollectionGrant,
    CollectReceipt,
    CollectRequest,
    ExpiryReceipt,
    QuestionExpiry,
    Record,
    Request,
    Result,
    Run,
    TerminalObserveRequest,
    decode_collect,
)
from factory.isolated_runs.environment import (
    Environment,
    read_collect_header,
    read_collected_artifacts,
)
from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    EndFrame,
    ObservationDecoder,
    ObservationRequest,
    PageFrame,
    ViewFrame,
)
from factory.paths import FACTORY_ROOT
from factory.processes.records import ProcessRun, ProcessState
from factory.project.profile_io import fingerprint
from factory.review.report_versions import origin_identity, versioned_report
from factory.runtime import command_worker
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    Artifact,
    ArtifactDeferred,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_core import atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("unit")
def test_collect_json_rejects_depth_and_member_excess_before_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Example(Record):
        values: list[str]

    exact = b'{"values":["{,}[]","\\"[","x","y"]}'
    monkeypatch.setattr(collect_contracts, "CLOSED_JOURNAL_MEMBERS", 8)
    assert len(decode_collect(Example, exact, len(exact)).values) == 4
    with patch.object(json, "loads", side_effect=AssertionError("decoded oversize")):
        with pytest.raises(ValueError, match="Invalid collect document"):
            decode_collect(Example, exact, len(exact) - 1)
        with pytest.raises(ValueError, match="Invalid collect document"):
            decode_collect(Example, exact[:-2] + b',"z"]}', 128)
        monkeypatch.setattr(collect_contracts, "CLOSED_JOURNAL_MEMBERS", 4096)
        with pytest.raises(ValueError, match="Invalid collect document"):
            decode_collect(Example, b"[" * 97 + b"]" * 97, 256)
    assert collect_contracts.bound_collect_shape(b"[" * 96 + b"]" * 96) == 192


@pytest.mark.level("integration")
def test_closed_source_checks_native_field_depth_before_inflating(
    request: pytest.FixtureRequest,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    with workflow_db.database(fixture.root) as db:
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO graph_collections VALUES (?, 'run', 'nested-fixture', 'one')", (run_id,)
        )
        (record,) = db.execute(
            """INSERT INTO graph_records (run_id,domain,collection,name,ordinal,sha256)
               VALUES (?, 'run', 'nested-fixture', '', 0, X'00') RETURNING id""",
            (run_id,),
        ).fetchone()
        db.executemany(
            "INSERT INTO graph_fields VALUES (?, ?, ?, '', 'list', NULL)",
            ((record, depth, depth - 1) for depth in range(CLOSED_JOURNAL_DEPTH + 1)),
        )
        isolated_run_history.check_source_metadata(db, run_id)
        db.execute(
            "INSERT INTO graph_fields VALUES (?, ?, ?, '', 'list', NULL)",
            (record, CLOSED_JOURNAL_DEPTH + 1, CLOSED_JOURNAL_DEPTH),
        )
        with pytest.raises(ValueError, match="source nesting"):
            isolated_run_history.check_source_metadata(db, run_id)
        db.rollback()


@pytest.mark.level("integration")
def test_stored_source_metadata_bytes_reject_only_the_oversized_bound_run(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    with workflow_db.database(fixture.root) as db:
        db.execute("BEGIN")
        foreign = "run-000000000ace"
        db.execute(
            """INSERT INTO runs(run_id,status,revision,workspace,current,origin,summary)
               VALUES (?, 'completed',0,'fixture',0,'direct',lower(hex(zeroblob(12*1024*1024))))""",
            (foreign,),
        )
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        baseline = isolated_run_history.check_source_metadata(db, run_id)
        db.set_trace_callback(None)
        plans = " ".join(
            row[3]
            for query in statements
            if "metadata_bytes" in query
            for row in db.execute("EXPLAIN QUERY PLAN " + query)
        )
        planned = (
            "sqlite_autoindex_graph_steps_2",
            "sqlite_autoindex_graph_attempts_2",
            "sqlite_autoindex_artifacts_2",
            "sqlite_autoindex_graph_fields_1",
            "sqlite_autoindex_lesson_hits_1",
            "graph_edges_by_run",
            "graph_records_by_run",
            "sealed_artifacts_by_run",
            "packet_deliveries_by_artifact",
            "report_lessons_by_report",
        )
        assert all(index in plans for index in planned)
        (record,) = db.execute(
            "SELECT id FROM graph_records WHERE run_id=? ORDER BY id LIMIT 1", (run_id,)
        ).fetchone()
        db.execute(
            """UPDATE graph_fields SET name='å',value='é'
               WHERE record_id=? AND ordinal=0""",
            (record,),
        )
        assert db.execute(
            "SELECT metadata_bytes FROM graph_fields WHERE record_id=? AND ordinal=0", (record,)
        ).fetchone() == (4,)
        with pytest.raises(sqlite3.OperationalError, match="generated column"):
            db.execute("UPDATE graph_fields SET metadata_bytes=0 WHERE record_id=?", (record,))
        with monkeypatch.context() as pressure:
            pressure.setattr(
                isolated_run_history,
                "ClosedReadBudget",
                lambda: ClosedReadBudget(
                    members_left=CLOSED_JOURNAL_MEMBERS - baseline.members_left - 1
                ),
            )
            with pytest.raises(ValueError, match="row budget"):
                isolated_run_history.check_source_metadata(db, run_id)
        db.execute(
            """UPDATE graph_fields SET value=lower(hex(zeroblob(12*1024*1024)))
               WHERE record_id=? AND ordinal=0""",
            (record,),
        )
        assert db.execute(
            "SELECT metadata_bytes FROM graph_fields WHERE record_id=? AND ordinal=0", (record,)
        ).fetchone() == (24 * 1024 * 1024 + 2,)
        with pytest.raises(ValueError, match="metadata budget"):
            isolated_run_history.check_source_metadata(db, run_id)
        db.execute("UPDATE graph_fields SET value='é' WHERE record_id=? AND ordinal=0", (record,))
        db.execute(
            "UPDATE graph_records SET name=lower(hex(zeroblob(12*1024*1024))) WHERE id=?",
            (record,),
        )
        with pytest.raises(ValueError, match="metadata budget"):
            isolated_run_history.check_source_metadata(db, run_id)
        db.rollback()


@pytest.mark.level("integration")
def test_terminal_observe_refuses_unsealed_source_before_state(
    tmp_path: Path, request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    directory = tmp_path / "receiver"
    directory.mkdir(mode=0o700)
    binding = Binding(
        run_id=run_id,
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="terminal expectation",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    assert receiver_read.observe_view(directory, bound_closed=True).run_id == run_id
    opening = TerminalObserveRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id=run_id),
            resource_id=binding.workspace,
        ),
        request_id="c" * 32,
        result_identity=Result(outcome="cancelled", reason="fixture result").identity,
        profile_id=None,
        collection=None,
    )
    with (
        patch.object(
            graph_state,
            "read",
            side_effect=AssertionError("unsealed State loaded for terminal observation"),
        ),
        patch(
            "sys.argv",
            ["receiver", "observe", str(directory), "terminal", opening.model_dump_json()],
        ),
        pytest.raises(SystemExit) as rejection,
    ):
        receiver.main()
    assert rejection.value.code == 1
    assert "Terminal Runtime journal is not sealed" in capsys.readouterr().err


@pytest.mark.level("integration")
def test_terminal_observe_keeps_the_authorized_binding_until_output(
    tmp_path: Path, request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    directory = tmp_path / "receiver"
    directory.mkdir(mode=0o700)
    binding = Binding(
        run_id=run_id,
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="terminal binding",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    result = Result(outcome="cancelled", reason="fixture result")
    fixture.ledger.archive("cancelled", result.reason)
    opening = TerminalObserveRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id=run_id),
            resource_id=binding.workspace,
        ),
        request_id="d" * 32,
        result_identity=result.identity,
        profile_id=None,
        collection=None,
    )
    wrong_result = opening.model_copy(update={"result_identity": "1" * 64})
    with (
        patch(
            "sys.argv",
            ["receiver", "observe", str(directory), "terminal", wrong_result.model_dump_json()],
        ),
        pytest.raises(SystemExit),
    ):
        receiver.main()
    captured = capsys.readouterr()
    assert captured.out == "" and "Terminal Runtime result differs" in captured.err
    authorize = receiver_transfer.require_collection_owner

    def replace_after_authorizing(
        source: Path, selected: CollectRequest | TerminalObserveRequest
    ) -> Binding:
        original = authorize(source, selected)
        replacement = binding.model_copy(update={"workspace": str(tmp_path)})
        atomic_json(directory / "start.json", replacement.model_dump())
        return original

    with (
        patch.object(
            receiver_transfer, "require_collection_owner", side_effect=replace_after_authorizing
        ),
        patch.object(
            isolated_run_history,
            "finite_observation_state",
            wraps=isolated_run_history.finite_observation_state,
        ) as selected_state,
        patch(
            "sys.argv",
            ["receiver", "observe", str(directory), "terminal", opening.model_dump_json()],
        ),
        pytest.raises(SystemExit) as rejection,
    ):
        receiver.main()
    selected_state.assert_called_once_with(fixture.root, run_id, terminal=True)
    assert rejection.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "Terminal Runtime binding changed" in captured.err


@pytest.mark.level("integration")
def test_same_file_closure_reopens_originals_without_collect(
    request: pytest.FixtureRequest,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = "run-0123456789ab"
    artifact_path = f".factory/memory/history/{run_id}/retained"
    result = Result(outcome="cancelled", reason="fixture complete " + "r" * (12 * 1024))
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    owner = Registry(fixture.root)
    run = Run(
        id=run_id,
        request=Request(key="same-file", task="fixture"),
        config_path=".factory/factory.yaml",
        profile_id=fixture.config["_project"]["data"]["id"],
        collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
        definition=definition,
        definition_sha256=digest(definition.encode()),
        mode="worktree",
        created_at=0.0,
        stage="archive",
        reserved=True,
        prepared_at=1.0,
        result=result,
        journal=workflow_db.DATABASE,
        resource_id=str(fixture.root),
    )
    owner.submit(run.request, run.config_path, lambda: run)
    environment = Environment(fixture.root, run)
    environment.directory.mkdir(mode=0o700, parents=True)
    environment.bind(str(fixture.root))
    source_binding = read_binding(environment.directory).model_copy(
        update={"config_path": fixture.config["_path"]}
    )
    atomic_json(environment.directory / "start.json", source_binding.model_dump(mode="json"))
    with use_environment({CONTROL: str(environment.directory)}):
        state = fixture.init()
        assert state["run_id"] == run_id and state["origin"] == "managed"
        old_run = "run-0123456789ac"
        with workflow_db.database(fixture.root) as db:
            db.execute(
                """INSERT INTO runs(run_id,status,revision,workspace,project_id,current,origin,sha256)
                   VALUES (?,'completed',1,?,?,0,'direct',?)""",
                (old_run, str(fixture.root), run.profile_id, "b" * 64),
            )
            db.executemany(
                """INSERT INTO lesson_searches(run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256)
                   VALUES (?,'write-label',?,1,?,?)""",
                [(old_run, "1" * 32, "hit", "1" * 64), (run_id, "2" * 32, "miss", "2" * 64)],
            )
        working_trace = sqlite_lesson_trace_repository.read_trace(fixture.root, None, 1)
        assert [search.run_id for search in working_trace.searches] == [run_id]
        fixture.ledger.runs.store_artifact(
            fixture.root, run_id, Artifact(artifact_path, "attachment", b"owner original")
        )
        lifecycle_graph.archive(fixture.ledger, "cancelled", result.reason, None)

    def terminal_command(workspace: Path, action: str, marker: str, wire: str) -> str:
        assert (workspace, action, marker) == (fixture.root, "observe", "terminal")
        opening = TerminalObserveRequest.model_validate_json(wire)
        assert opening.result_identity == result.identity
        assert len(result.reason.encode()) > COLLECT_REQUEST_BYTES
        assert len(wire.encode()) <= COLLECT_REQUEST_BYTES and result.reason not in wire
        reply = StringIO()
        with (
            redirect_stdout(reply),
            patch("sys.argv", ["receiver", action, str(environment.directory), marker, wire]),
        ):
            receiver.main()
        return reply.getvalue()

    with (
        patch.object(environment, "call", side_effect=terminal_command),
        patch.object(environment, "collect") as unused,
    ):
        started = receiver_read.process_started(os.getpid())
        assert started is not None
        pid_file = environment.directory / "receiver.pid"
        clean_file = environment.directory / "receiver.exited"
        atomic_json(pid_file, {"pid": os.getpid(), "started": started})
        atomic_json(clean_file, {"exit_code": 0})
        with pytest.raises(ValueError, match="Original local receiver cessation is unproved"):
            asyncio.run(history.prepare_closure(fixture.root, run, environment, fixture.root))
        pid_file.unlink()
        clean_file.unlink()
        asyncio.run(history.prepare_closure(fixture.root, run, environment, fixture.root))
    unused.assert_not_called()
    capture = environment.directory.parent / "terminal-input"
    assert {entry.name for entry in capture.iterdir()} == {"capture.json", "complete.json"}
    with history.open_verified_closure(
        fixture.root, Registry(fixture.root).get(run_id)
    ) as verified:
        assert verified.tail is None and verified.checkpoint.placement.same_file
        assert verified.journal.entries[0].descriptor.path == artifact_path
    private_trace = sqlite_lesson_trace_repository.read_trace(fixture.root, None, 1)
    assert [search.run_id for search in private_trace.searches] == [old_run]
    assert private_trace.search_counts == {"hit": 1, "miss": 0, "error": 0}
    with workflow_db.database(fixture.root, control=True) as db:
        assert artifacts.verified_incoming(db, run_id) == ()
        assert db.execute("SELECT run_id FROM closed_runs").fetchall() == [(old_run,)]
        db.execute(
            "UPDATE artifact_blobs SET body=? WHERE sha256=?",
            (b"altered original", digest(b"owner original")),
        )
    with pytest.raises(ValueError, match="mismatch"):
        with history.open_verified_closure(fixture.root, run):
            pytest.fail("A changed original must not reopen")
    assert history.ready_result(fixture.root, run_id) is None
    with workflow_db.database(fixture.root, control=True) as db:
        db.execute(
            "UPDATE artifact_blobs SET body=? WHERE sha256=?",
            (b"owner original", digest(b"owner original")),
        )
        original_rows = db.execute(
            "SELECT artifact_id,ordinal,path FROM artifacts ORDER BY ordinal"
        ).fetchall()
    with (
        patch("factory.isolated_runs.history.load_config", return_value=fixture.config),
        patch.object(artifacts, "_put_body", side_effect=AssertionError("same-file recopied body")),
        history.open_verified_closure(fixture.root, run) as verified,
    ):
        accepted = history.accept_result(fixture.root, run, verified, None, None)
        assert history.accept_result(fixture.root, run, None, None, None) == accepted
        for changed_owner in (
            {"profile_id": "foreign-profile"},
            {"collection": CollectionGrant(allowed=True, policy_sha256="1" * 64)},
        ):
            with pytest.raises(ValueError, match="different closure evidence"):
                history.ready_result(
                    fixture.root,
                    run_id,
                    journal=verified.journal.model_copy(update=changed_owner),
                )
    accepted_trace = sqlite_lesson_trace_repository.read_trace(fixture.root, None, 1)
    assert [search.run_id for search in accepted_trace.searches] == [run_id]
    assert accepted_trace.search_counts == {"hit": 1, "miss": 1, "error": 0}
    with workflow_db.read_only(), workflow_db.database(fixture.root, control=True) as db:
        assert db.execute("SELECT run_id FROM closed_runs ORDER BY run_id").fetchall() == [
            (run_id,),
            (old_run,),
        ]
        assert (
            db.execute("SELECT artifact_id,ordinal,path FROM artifacts ORDER BY ordinal").fetchall()
            == original_rows
        )


@pytest.mark.level("integration")
def test_closed_collect_preserves_ordered_evidence_at_the_metadata_boundary(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    directory = tmp_path / "receiver"
    directory.mkdir(mode=0o700)
    binding = Binding(
        run_id=run_id,
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="closure metadata",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    snapshot = "a" * 64
    review_id = "code-review-" + "b" * 28
    policy = {"grouping": {"max_files": 4}}
    review = ProcessRun(
        run_id=review_id,
        process="code-review",
        subject={
            "workspace": binding.workspace,
            "manifest": {"snapshot_id": snapshot},
            "rules_policy": {**policy, "id": fingerprint(policy)},
        },
        definitions={"code-review": "name: pinned"},
        handlers={},
        state=ProcessState(phase="reviewing"),
        revision=0,
    )
    sqlite_process_repository.create(fixture.root, review)
    review.state.facts["final"] = [
        {"result": {"snapshot_id": snapshot, "rules_policy_id": fingerprint(policy)}}
    ]
    sqlite_process_repository.save(fixture.root, review, "publish", "publish", "publish", {})
    reference, _ = versioned_report(review)
    with fixture.ledger.locked():
        state = fixture.ledger.read()
        state["final_review"] = {"launch": "manual", "mode": "auto", "base_sha": None}
        state["events"].extend(
            {
                "at": float(index),
                "event": "task_checkout_reserved",
                "task": "label",
                "reason": "fixture",
            }
            for index in range(4096)
        )
        fixture.ledger.save(
            state,
            "review_linked",
            node="review-change",
            handoff=review_id,
            request_id="review-change",
            review_origin_id=origin_identity(review),
            review_snapshot_id=snapshot,
            review_report=reference,
            sha256=reference["sha256"],
        )
    stdout = b"fixture stdout body deliberately excluded from metadata"
    stdout_path = f".factory/memory/history/{run_id}/registered.stdout"
    fixture.ledger.runs.store_artifact(
        fixture.root, run_id, Artifact(stdout_path, "stdout", stdout)
    )
    with workflow_db.database(fixture.root) as db:
        search = db.execute(
            """INSERT INTO lesson_searches(run_id,node_id,dispatch_id,elapsed_ms,status,query_sha256)
               VALUES (?,?,?,2,'hit',?)""",
            (run_id, "write-label", "c" * 32, "d" * 64),
        ).lastrowid
        db.execute(
            "INSERT INTO lesson_hits VALUES (?,0,'fixture-lesson','project','r1')", (search,)
        )
        db.execute(
            "INSERT INTO lesson_search_evidence VALUES (?,?,?)", (search, "fixture", "e" * 64)
        )
    result = receiver_lifecycle.stop(directory, "fixture closed").result
    assert result is not None
    with review_db.database(fixture.root, write=True) as db:
        db.execute(
            """INSERT INTO process_transitions(run_id,revision,request_id,command,event,result_id,state_id)
               SELECT run_id,2,'after-cut','ignored',lower(hex(zeroblob(12*1024*1024))),result_id,state_id
               FROM process_transitions WHERE run_id=? AND revision=1""",
            (review_id,),
        )
        db.execute("UPDATE process_runs SET revision=2 WHERE run_id=?", (review_id,))
    collect = CollectRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id=run_id),
            resource_id=binding.workspace,
        ),
        request_id="a" * 32,
        purpose="closure",
        result=result,
        profile_id=None,
        collection=None,
    )
    began = time.monotonic()
    tracemalloc.start()
    try:
        receipt = receiver_transfer.collect(directory, collect)
        output = directory / COLLECT_OUTPUT
        with output.open("rb") as file:
            payload = read_collect_header(file, CLOSED_JOURNAL_BYTES)
            assert file.read(1) == b""
        journal = decode_collect(ClosedJournal, payload, CLOSED_JOURNAL_BYTES)
        isolated_run_history.verify_closed_journal(journal)
        _, memory = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(
        f"closure_measurement bytes={len(payload)} peak_traced_bytes={memory} seconds={time.monotonic() - began:.3f}"
    )
    assert receipt.size == len(payload) + 4 and stdout not in payload
    assert journal.state["events"] == fixture.ledger.read()["events"]
    assert journal.state["definitions"] == fixture.ledger.read()["definitions"]
    assert set(journal.review_cuts) == {review_id}
    assert journal.review_documents and journal.hits == ((0, 0, "fixture-lesson", "project", "r1"),)
    assert journal.search_evidence == ((0, "fixture", "e" * 64),)
    entry = next(item.descriptor for item in journal.entries if item.descriptor.path == stdout_path)
    assert (entry.size, entry.sha256) == (len(stdout), digest(stdout))
    with monkeypatch.context() as limits:
        members = collect_contracts.bound_collect_shape(payload)
        limits.setattr(receiver_transfer, "CLOSED_JOURNAL_BYTES", len(payload))
        limits.setattr(receiver_transfer, "CLOSED_JOURNAL_MEMBERS", members)
        limits.setattr(collect_contracts, "CLOSED_JOURNAL_MEMBERS", members)
        assert receiver_transfer.encode_closed_journal(journal) == payload
        assert decode_collect(ClosedJournal, payload, len(payload)) == journal
        limits.setattr(receiver_transfer, "CLOSED_JOURNAL_MEMBERS", members - 1)
        with pytest.raises(ValueError, match="row budget"):
            receiver_transfer.encode_closed_journal(journal)
        limits.setattr(collect_contracts, "CLOSED_JOURNAL_MEMBERS", members - 1)
        with pytest.raises(ValueError, match="Invalid collect document"):
            decode_collect(ClosedJournal, payload, len(payload))
        limits.setattr(receiver_transfer, "CLOSED_JOURNAL_MEMBERS", members)
        limits.setattr(receiver_transfer, "CLOSED_JOURNAL_BYTES", len(payload) - 1)
        with pytest.raises(ValueError, match="metadata budget"):
            receiver_transfer.encode_closed_journal(journal)
        with pytest.raises(ValueError, match="Invalid collect document"):
            decode_collect(ClosedJournal, payload + b" ", len(payload))
    review_document = journal.review_documents[-1]
    with patch.object(
        graph_documents,
        "import_document",
        side_effect=AssertionError("imported before inner shape preflight"),
    ):
        for inner, reason in (
            ("[" * 97 + "]" * 97, "nesting"),
            ("[" + "0," * CLOSED_JOURNAL_MEMBERS + "0]", "member count"),
            ("\ud800", "document text"),
        ):
            unreadable = journal.model_copy(
                update={"review_documents": (replace(review_document, payload=inner),)}
            )
            with pytest.raises(ValueError, match=reason):
                isolated_run_history.verify_closed_journal(unreadable)
        small = replace(review_document, payload='["one","two"]')
        cumulative = journal.model_copy(
            update={"documents": (small,), "review_documents": (small,)}
        )
        with patch.object(
            isolated_run_history,
            "ClosedReadBudget",
            side_effect=lambda: ClosedReadBudget(members_left=6),
        ):
            isolated_run_history.check_closed_documents(cumulative)
        with (
            patch.object(
                isolated_run_history,
                "ClosedReadBudget",
                side_effect=lambda: ClosedReadBudget(members_left=5),
            ),
            pytest.raises(ValueError, match="member count"),
        ):
            isolated_run_history.verify_closed_journal(cumulative)
    assert output.stat().st_size == receipt.size
    with (
        patch.object(
            isolated_run_history,
            "ClosedReadBudget",
            side_effect=lambda: ClosedReadBudget(bytes_left=4096),
        ),
        patch.object(
            isolated_run_history, "_sealed_state", side_effect=AssertionError("loaded oversize")
        ),
        pytest.raises(ValueError, match="metadata budget"),
    ):
        receiver_read.observe_view(directory, bound_closed=True)
    with (
        patch.object(
            isolated_run_history,
            "ClosedReadBudget",
            side_effect=lambda: ClosedReadBudget(bytes_left=4096),
        ),
        patch.object(
            isolated_run_history, "_verify_source", side_effect=AssertionError("loaded oversize")
        ),
        pytest.raises(ValueError, match="metadata budget"),
    ):
        receiver_transfer.collect(directory, collect)
    assert output.stat().st_size == receipt.size
    replacement = directory / "receiver.pid"

    def changed_process(_journal: ClosedJournal) -> bytes:
        atomic_json(replacement, {"pid": os.getpid(), "started": "fixture replacement"})
        return payload

    with (
        patch.object(receiver_transfer, "encode_closed_journal", side_effect=changed_process),
        pytest.raises(ValueError, match="original Runtime process identity changed"),
    ):
        receiver_transfer.collect(directory, collect)
    with output.open("rb") as file:
        assert read_collect_header(file, CLOSED_JOURNAL_BYTES) == payload
    replacement.unlink()
    with review_db.database(fixture.root, write=True) as db:
        db.execute(
            """UPDATE process_transitions
               SET event=lower(hex(zeroblob(12*1024*1024))) WHERE run_id=? AND revision=1""",
            (review_id,),
        )
    with pytest.raises(ValueError, match="metadata budget"):
        receiver_transfer.collect(directory, collect)
    assert output.stat().st_size == receipt.size


@pytest.mark.level("integration")
def test_terminal_collect_streams_one_large_artifact_only_after_cessation(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run_id = fixture.init()["run_id"]
    directory = tmp_path / "control"
    directory.mkdir(mode=0o700)
    binding = Binding(
        run_id=run_id,
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="large collect",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    source = FactSource(
        address=RunAddress(factory_id="fixture", run_id=run_id), resource_id=str(fixture.root)
    )
    content = tmp_path / "large"
    block = b"x" * ARTIFACT_CHUNK_BYTES
    with content.open("wb") as stream:
        for _ in range((64 * 1024 * 1024) // len(block)):
            stream.write(block)
        stream.write(b"!")
    size = content.stat().st_size
    fixture.ledger.runs.store_artifact(
        fixture.root,
        run_id,
        Artifact(f".factory/memory/history/{run_id}/large", "attachment", content),
    )
    live = CollectRequest(
        source=source,
        profile_id=None,
        collection=None,
        request_id="1" * 32,
        purpose="artifacts",
        window=ArtifactRange(0, 1),
    )
    deferred = receiver_transfer.collect(directory, live)
    path = directory / COLLECT_OUTPUT
    with path.open("rb") as stream:
        reply = read_collected_artifacts(stream, live, deferred)
        assert isinstance(reply, ArtifactDeferred) and reply.first.descriptor.size == size
        assert not stream.read(1)
    terminal = CollectRequest(
        source=source,
        profile_id=None,
        collection=None,
        request_id="2" * 32,
        purpose="artifacts",
        window=ArtifactRange(0, 1, 1, size),
        result=Result(outcome="cancelled", reason="fixture ceased"),
        seal="a" * 64,
    )
    previous = path.read_bytes()
    with pytest.raises(ValueError, match="journal seal differs"):
        receiver_transfer.collect(directory, terminal)
    assert path.read_bytes() == previous
    command = receiver_lifecycle.stop(directory, "fixture ceased")
    assert command.result == terminal.result
    with workflow_db.read_only(), workflow_db.database(fixture.root) as db:
        mark = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
    terminal = terminal.model_copy(update={"seal": mark})
    receipt = receiver_transfer.collect(directory, terminal)
    assert size == 67_108_865 and receipt.size > size
    with path.open("rb") as stream:
        page = read_collected_artifacts(stream, terminal, receipt)
        assert isinstance(page, ArtifactPage) and page.entries == (reply.first,)
        artifacts.verify_stream(page.entries, stream)
        assert stream.read(1) == b"x"
    with pytest.raises(ValueError, match="byte limit"):
        receiver_transfer.collect(
            directory, terminal.model_copy(update={"window": ArtifactRange(0, 1, 1, size - 1)})
        )
    assert path.stat().st_size == receipt.size
    for table in ("artifacts", "sealed_artifacts"):
        with workflow_db.database(fixture.root) as db:
            db.execute(f"UPDATE {table} SET kind=? WHERE run_id=?", ("x" * 300_000, run_id))
        with (
            patch.object(artifacts, "collect", side_effect=AssertionError("loaded descriptor")),
            pytest.raises(ValueError, match="metadata is missing or exceeds"),
        ):
            receiver_transfer.collect(directory, terminal)
        assert path.stat().st_size == receipt.size
        with workflow_db.database(fixture.root) as db:
            db.execute(f"UPDATE {table} SET kind='attachment' WHERE run_id=?", (run_id,))
    with workflow_db.database(fixture.root) as db:
        db.execute("UPDATE runs SET sha256=? WHERE run_id=?", ("a" * 300_000, run_id))
    monkeypatch.setattr(receiver_transfer, "CLOSED_JOURNAL_BYTES", 256 * 1024)
    with pytest.raises(ValueError, match="journal metadata is missing or exceeds its limit"):
        receiver_transfer.collect(directory, terminal)
    assert path.stat().st_size == receipt.size


@pytest.mark.level("integration")
class RemotePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup)
        self.root = self.fixture.root
        self.control = self.root / "control"
        self.bin = self.root / "bin"
        self.executable(self.bin / "codex")

    def executable(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 19\n", encoding="utf-8")
        path.chmod(0o755)

    def config(self, model: str = "sol") -> Path:
        def configure(data: dict[str, Any]) -> None:
            data["orchestrator"] = {"model": "sol"}
            data["models"]["fixture-claude"] = {"id": "fixture-claude", "adapter": "claude"}
            data["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = model
            data["acpx"]["command"] = CLIENT_COMMAND

        config = self.fixture.config_file(configure)
        binding = Binding(
            run_id=RemoteReceiverTests.RUN,
            workspace=str(self.root),
            config_path=config.relative_to(self.root).as_posix(),
            mode="container",
            task="fixture readiness",
            resource_id=RemoteReceiverTests.RESOURCE,
        )
        atomic_json(self.control / "start.json", binding.model_dump())
        return config

    def preflight(self) -> Mock:
        with (
            chdir(self.root),
            patch.dict(os.environ, {"PATH": os.pathsep.join((str(self.bin), "tools"))}, clear=True),
            patch.object(
                receiver_prepare, "_remote_environment", return_value={"OPENAI_API_KEY": "fixture"}
            ),
            patch(
                "factory.isolated_runs.receiver_prepare.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
        ):
            receiver_prepare.remote_preflight(self.control)
        return run

    def assert_only_login_probes(self, run: Mock) -> None:
        self.assertEqual(
            [item.args[0] for item in run.call_args_list],
            [
                ["codex", "-c", 'cli_auth_credentials_store="file"', "login", "--with-api-key"],
                ["codex", "login", "status"],
            ],
        )

    def test_remote_preflight_requires_selected_native_worker_executable(self) -> None:
        self.config("fixture-claude")
        with self.assertRaisesRegex(ValueError, "Missing native worker executable: claude"):
            self.preflight()
        self.executable(self.bin / "claude")
        self.assert_only_login_probes(self.preflight())

    def test_review_checker_prepares_development_runtime_before_coordinator(self) -> None:
        profile = """\
id: fixture-readiness
gates:
  - id: review-checker
    at: [code-review.complete]
    checks:
      - id: full-checker
        level: slice
        kind: static
        method: full checker
        execution: {argv: [make, all], cwd: variant, timeout_seconds: 10}
"""
        self.fixture.fixture_policy = profile.replace(
            "argv: [make, all]", "runner: factory-check, argv: [make, all]"
        )
        self.config()
        source = self.root / "variant"
        source.mkdir(parents=True)
        (source / "Makefile").touch()
        make = self.bin / "make"
        self.executable(make)
        run = self.preflight()
        self.assertIn(
            [str(make.resolve()), "setup-dev"],
            [call.args[0] for call in run.call_args_list],
        )
        setup = next(
            call
            for call in run.call_args_list
            if call.args[0] == [str(make.resolve()), "setup-dev"]
        )
        self.assertEqual(setup.kwargs["cwd"], source.resolve())
        self.assertEqual(setup.kwargs["env"]["FACTORY_SETUP_PYTHON"], sys.executable)

    def test_unmarked_make_all_needs_no_factory_development_environment(self) -> None:
        self.fixture.fixture_policy = """\
id: fixture-readiness
gates:
  - id: review-checker
    at: [code-review.complete]
    checks:
      - id: make-check
        level: slice
        kind: static
        method: project Make command
        execution: {argv: [make, all], cwd: ., timeout_seconds: 10}
"""
        self.config()
        self.assert_only_login_probes(self.preflight())

    def test_remote_preflight_resolves_project_test_commands_in_each_stage_cwd(self) -> None:
        self.fixture.fixture_policy = """\
id: fixture-readiness
gates:
  - id: fixture-tests
    at: [implement.verify]
    checks:
      - id: composite-suite
        level: final
        kind: tests
        method: exercise the composite fixture
        execution: {argv: [], cwd: ., timeout_seconds: 10, stages: [prepare-suite, unit-suite]}
      - id: prepare-suite
        level: final
        kind: static
        method: prepare the fixture
        execution: {argv: [prepare-suite], cwd: suite, timeout_seconds: 10}
      - id: unit-suite
        level: final
        kind: tests
        method: run the fixture test
        execution: {argv: [./test-suite], cwd: suite, timeout_seconds: 10}
  - id: special-review
    at: [code-review.complete]
    checks:
      - id: unrelated-review-tool
        level: slice
        kind: tests
        method: run only in a different process
        execution: {argv: [not-required-for-implement], cwd: ., timeout_seconds: 10}
"""
        self.config()
        self.executable(self.root / "test-suite")
        self.executable(self.root / "suite" / "test-suite")
        with self.assertRaisesRegex(
            ValueError, "Project test executable unavailable.*prepare-suite"
        ):
            self.preflight()
        self.executable(self.root / "suite" / "tools" / "prepare-suite")
        (self.root / "suite" / "test-suite").unlink()
        with self.assertRaisesRegex(ValueError, "Project test executable unavailable.*unit-suite"):
            self.preflight()
        self.executable(self.root / "suite" / "test-suite")
        self.assert_only_login_probes(self.preflight())

    def test_remote_preflight_uses_installed_acpx_runner_for_selected_profile(self) -> None:
        config = self.config("glm-5-3")
        self.executable(self.bin / "zcode-acp")
        with self.assertRaisesRegex(ValueError, "ACPX is not installed"):
            self.preflight()
        self.executable(client_path(config.parent / CLIENT_DIRECTORY))
        self.assert_only_login_probes(self.preflight())


@pytest.mark.level("integration")
class RemoteReceiverTests(unittest.TestCase):
    RUN = "run-0123456789ab"
    RESOURCE = "sandbox-test-resource"
    ATTEMPT = "1" * 32

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(strict=True)
        binding = Binding(
            run_id=self.RUN,
            workspace=str(self.directory),
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id=self.RESOURCE,
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        atomic_json(self.directory / "model-env.json", {"OPENAI_API_KEY": "fixture-model-key"})

    def test_observe_records_first_proven_acpx_session_start(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        state = fixture.init()
        bundle = "a" * 64
        binding = read_binding(self.directory).model_copy(
            update={
                "workspace": str(fixture.root),
                "run_id": state["run_id"],
                "task": "factory-pilot:sha256:" + bundle,
                "pilot_bundle_sha256": bundle,
            }
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        self.assertIsNone(receiver_read.observe(self.directory).first_worker_at)
        fixture.start("write-label")
        started = fixture.ledger.read()["events"][-1]
        self.assertEqual(started["event"], "bound")
        self.assertEqual(receiver_read.observe(self.directory).first_worker_at, started["at"])

    def test_expiry_refuses_old_generation_and_replays_the_original_verdict(self) -> None:
        binding = read_binding(self.directory).model_copy(
            update={"start_attempt_id": self.ATTEMPT, "answer_timeout": 10}
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        atomic_json(
            self.directory / "start-receipt.json",
            receiver_records.StartReceipt(
                run_id=self.RUN,
                resource_id=self.RESOURCE,
                start_attempt_id=self.ATTEMPT,
            ).model_dump(),
        )
        old = QuestionExpiry(
            run_id=self.RUN,
            start_attempt_id=self.ATTEMPT,
            question_id="previous",
            dispatch_id="d" * 32,
            epoch=0,
            kind="worker",
        )
        current = QuestionExpiry(
            run_id=self.RUN,
            start_attempt_id=self.ATTEMPT,
            question_id="current",
            dispatch_id="e" * 32,
            epoch=1,
            kind="worker",
        )
        state = {
            "status": "active",
            "nodes": {"work": {"dispatch_id": current.dispatch_id, "status": "running"}},
            "sessions": {"worker": {"handle": "new"}},
            "epochs": {"worker": current.epoch},
            "events": [],
            "pilot_questions": {
                command.question_id: {
                    "dispatch_id": command.dispatch_id,
                    "epoch": command.epoch,
                    "node_id": "work",
                    "agent_id": "worker",
                    "handle": handle,
                    "delivery": "open",
                }
                for command, handle in ((old, "old"), (current, "new"))
            },
        }
        marker = self.directory / "stop.json"
        with patch.object(receiver_read, "journal", return_value=state):
            rejected = receiver_commands.question_expiry(self.directory, old)
            self.assertFalse(rejected.applied)
            self.assertFalse(marker.exists())
            with (
                patch.object(
                    receiver_commands, "atomic_json", side_effect=self._lose_expiry_reply
                ) as write,
                self.assertRaisesRegex(OSError, "lost receipt"),
            ):
                receiver_commands.question_expiry(self.directory, current)
            self.assertTrue(marker.exists())
            self.assertEqual(
                [call.args[0] for call in write.call_args_list],
                [marker, self.directory / f"expiry-{current.command_id}.json"],
            )
        with patch.object(receiver_read, "journal", return_value={"status": "cancelled"}):
            applied = receiver_commands.question_expiry(self.directory, current)
            self.assertTrue(applied.applied)
            self.assertEqual(receiver_commands.question_expiry(self.directory, current), applied)
            self.assertEqual(receiver_commands.question_expiry(self.directory, old), rejected)

    @staticmethod
    def _lose_expiry_reply(path: Path, payload: object) -> None:
        if path.name.startswith("expiry-"):
            raise OSError("lost receipt")
        atomic_json(path, payload)

    def test_disconnect_after_spawn_reuses_attempt_and_same_receipt(self) -> None:
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=self.RUN),
            resource_id=self.RESOURCE,
            start_attempt_id=self.ATTEMPT,
        )
        bundle = "a" * 64
        binding = read_binding(self.directory).model_copy(
            update={
                "opensandbox": True,
                "start_attempt_id": scope.start_attempt_id,
                "worker_scope": scope,
                "task": "factory-pilot:sha256:" + bundle,
                "pilot_bundle_sha256": bundle,
            }
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        with (
            patch(
                "factory.isolated_runs.receiver_lifecycle.subprocess.Popen",
                return_value=Mock(pid=os.getpid()),
            ) as spawn,
            patch.object(receiver_read, "process_started", return_value="fixture-process-birth"),
        ):
            self.assertIsNone(
                receiver_lifecycle.remote_start(self.directory, self.RESOURCE, self.ATTEMPT)
            )
            self.assertIsNone(
                receiver_lifecycle.remote_start(self.directory, self.RESOURCE, self.ATTEMPT)
            )
            spawn.assert_called_once()
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertTrue(all("fixture-model-key" not in arg for arg in spawn.call_args.args[0]))
        with (
            patch.object(receiver_lifecycle, "parse_yaml", return_value={}),
            patch.object(
                receiver_lifecycle,
                "validate_settings",
                return_value={"implement": {"pilot_bundle_sha256": bundle}},
            ),
            patch.object(receiver_lifecycle, "load_pilot_bundle"),
            patch.object(receiver_read, "process_started", return_value="fixture-process-birth"),
            patch.object(receiver_driver, "start_pilot") as runtime,
            patch.object(receiver_read, "journal", return_value=None),
        ):
            config = self.directory / binding.config_path
            config.parent.mkdir()
            config.write_text("{}", encoding="utf-8")
            receiver_lifecycle.start(self.directory, remote=True)
            receiver_lifecycle.start(self.directory, remote=True)
            runtime.assert_called_once()
            observation = receiver_read.observe(self.directory)
        receipt = receiver_records.StartReceipt(
            run_id=self.RUN, resource_id=self.RESOURCE, start_attempt_id=self.ATTEMPT
        )
        self.assertEqual(
            receiver_lifecycle.remote_start(self.directory, self.RESOURCE, self.ATTEMPT), receipt
        )
        self.assertEqual(observation.start_receipt, receipt)
        source = FactSource(
            address=scope.address,
            resource_id=scope.resource_id,
            start_attempt_id=scope.start_attempt_id,
        )
        with patch.object(receiver_read, "journal", return_value=None) as read_journal:
            self.assertIsNone(receiver_read.read_fact_page(self.directory, source, 0))
            with self.assertRaisesRegex(ValueError, "Previously observed Ledger is unavailable"):
                receiver_read.read_fact_page(self.directory, source, 1)
            self.assertEqual(read_journal.call_count, 2)
            for changed in (
                source.model_copy(update={"generation": "8" * 64}),
                source.model_copy(update={"resource_id": "wrong"}),
                source.model_copy(update={"start_attempt_id": "9" * 32}),
            ):
                with self.assertRaisesRegex(ValueError, "another Runtime binding"):
                    receiver_read.read_fact_page(self.directory, changed, 0)
            with (
                patch.object(receiver_read, "start_receipt", return_value=None),
                self.assertRaisesRegex(ValueError, "confirmation of the original Runtime start"),
            ):
                receiver_read.read_fact_page(self.directory, source, 0)
            self.assertEqual(read_journal.call_count, 2)
        process = receiver_read.read_process(self.directory, "receiver")
        assert process is not None
        self.assertEqual(process.pid, os.getpid())
        with self.assertRaisesRegex(ValueError, "start attempt changed"):
            receiver_lifecycle.remote_start(self.directory, self.RESOURCE, "2" * 32)

    def test_unqualified_remote_start_never_spawns(self) -> None:
        with (
            patch("factory.isolated_runs.receiver_lifecycle.subprocess.Popen") as spawn,
            self.assertRaisesRegex(ValueError, "scoped Runtime"),
        ):
            receiver_lifecycle.remote_start(self.directory, self.RESOURCE, self.ATTEMPT)
        spawn.assert_not_called()
        self.assertFalse((self.directory / "start-intent.json").exists())

    def test_worker_grant_checks_receipt_request_and_stop_under_lock(self) -> None:
        binding = read_binding(self.directory).model_copy(update={"start_attempt_id": self.ATTEMPT})
        atomic_json(self.directory / "start.json", binding.model_dump())
        receipt = receiver_records.StartReceipt(
            run_id=self.RUN, resource_id=self.RESOURCE, start_attempt_id=self.ATTEMPT
        )
        atomic_json(self.directory / "start-receipt.json", receipt.model_dump())
        lease = Lease(run_id=self.RUN, dispatch="2" * 32, pool="test")
        request = self.directory / "leases" / f"{lease.dispatch}.request"
        atomic_json(request, lease.model_dump())
        checksum = lease.fingerprint()
        grant = request.with_suffix(".granted")
        with self.assertRaisesRegex(ValueError, "current start receipt"):
            receiver_commands.remote_grant(
                self.directory, self.RESOURCE, "3" * 32, lease.dispatch, checksum
            )
        with self.assertRaisesRegex(ValueError, "request changed"):
            receiver_commands.remote_grant(
                self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, "bad-checksum"
            )
        self.assertFalse(grant.exists())
        receiver_commands.remote_grant(
            self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum
        )
        stat = grant.stat()
        receiver_commands.remote_grant(
            self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum
        )
        self.assertEqual(grant.stat().st_mtime_ns, stat.st_mtime_ns)
        atomic_json(self.directory / "stop.json", {"reason": "fixture stop"})
        with self.assertRaisesRegex(ValueError, "Stop was recorded"):
            receiver_commands.remote_grant(
                self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum
            )

    def test_scoped_opensandbox_worker_rejects_legacy_grant_and_unconfirmed_start(self) -> None:
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=self.RUN),
            resource_id=self.RESOURCE,
            start_attempt_id=self.ATTEMPT,
        )
        bundle = "a" * 64
        binding = read_binding(self.directory).model_copy(
            update={
                "opensandbox": True,
                "start_attempt_id": scope.start_attempt_id,
                "worker_scope": scope,
                "task": "factory-pilot:sha256:" + bundle,
                "pilot_bundle_sha256": bundle,
            }
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        lease = Lease(run_id=self.RUN, dispatch="2" * 32, pool="test")
        request = self.directory / "leases" / f"{lease.dispatch}.request"
        atomic_json(request, lease.model_dump())
        ticket = worker_ticket(scope, lease)
        with self.assertRaisesRegex(ValueError, "original OpenSandbox start receipt"):
            receiver_commands.worktree_grant(self.directory, ticket)
        receipt = receiver_records.StartReceipt(
            run_id=self.RUN, resource_id=self.RESOURCE, start_attempt_id=self.ATTEMPT
        )
        atomic_json(self.directory / "start-receipt.json", receipt.model_dump())
        with self.assertRaisesRegex(ValueError, "current start receipt"):
            receiver_commands.remote_grant(
                self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, ticket.fingerprint
            )
        foreign = ticket.model_copy(update={"pool": "other-pool"})
        with self.assertRaisesRegex(ValueError, "Worker grant was exchanged"):
            receiver_commands.worktree_grant(self.directory, foreign)
        self.assertFalse(request.with_suffix(".granted").exists())
        self.assertEqual(receiver_commands.worktree_grant(self.directory, ticket), ticket)
        with (
            patch.object(receiver_prepare, "_pilot_supervisor", return_value=None) as supervisor,
            self.assertRaisesRegex(ValueError, "supervisor is not qualified"),
        ):
            receiver_prepare.sandbox_supervisor(self.directory, binding)
        supervisor.assert_called_once()
        self.assertEqual(supervisor.call_args.args[0], Path(binding.workspace))
        self.assertEqual(supervisor.call_args.kwargs, {"shared": False})

    def test_collect_reads_committed_wal_without_touching_writer(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        state = fixture.init()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(fixture.root),
            config_path=".factory/factory.yaml",
            mode="shared",
            task="fixture",
        )
        self.directory.chmod(0o700)
        atomic_json(self.directory / "start.json", binding.model_dump())
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=binding.run_id),
            resource_id=str(fixture.root),
        )
        request = CollectRequest(
            source=source,
            request_id="a" * 32,
            profile_id=None,
            collection=None,
            purpose="artifacts",
            window=ArtifactRange(0, 1),
        )
        database = workflow_db.database_path(fixture.root)
        stale = self.directory / "collect.pending"
        stale.write_bytes(b"interrupted previous collect")
        name = f".factory/memory/history/{binding.run_id}/wal-artifact"
        with closing(sqlite3.connect(database)) as active:
            self.assertEqual(active.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            artifacts.put(active, binding.run_id, Artifact(name, "attachment", b"wal body"))
            active.commit()
            wal = Path(f"{database}-wal")
            before = (database.read_bytes(), wal.read_bytes())
            receipt = receiver_transfer.collect(self.directory, request)
            with (self.directory / COLLECT_OUTPUT).open("rb") as transfer:
                page = read_collected_artifacts(transfer, request, receipt)
                assert isinstance(page, ArtifactPage)
                self.assertEqual(
                    (name, digest(b"wal body")),
                    (page.entries[0].descriptor.path, page.entries[0].descriptor.sha256),
                )
                self.assertEqual(b"wal body", transfer.read())
            self.assertEqual((database.read_bytes(), wal.read_bytes()), before)
            newer = f".factory/memory/history/{binding.run_id}/newer-artifact"
            fixture.ledger.runs.store_artifact(
                fixture.root, binding.run_id, Artifact(newer, "attachment", b"next body")
            )
            self.assertEqual(2, fixture.ledger.runs.artifact_head(fixture.root, binding.run_id))
        self.assertEqual(stale.read_bytes(), b"interrupted previous collect")

    def test_collect_rejects_foreign_scope_and_symlink_without_replacing_output(self) -> None:
        binding = read_binding(self.directory)
        self.directory.chmod(0o700)
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=binding.run_id),
            resource_id="wrong",
        )
        request = CollectRequest(
            source=source,
            request_id="a" * 32,
            profile_id=None,
            collection=None,
            purpose="artifacts",
            window=ArtifactRange(0, 1),
        )
        output = self.directory / COLLECT_OUTPUT
        output.write_bytes(b"existing output")
        with self.assertRaisesRegex(ValueError, "another Runtime binding"):
            receiver_transfer.collect(self.directory, request)
        self.assertEqual(output.read_bytes(), b"existing output")
        other = self.directory / "other"
        output.rename(other)
        output.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "Unsafe collect output"):
            receiver_transfer._publish_collect(self.directory, request, b"{}", (), 0, lambda: None)
        self.assertTrue(output.is_symlink())
        self.assertEqual(other.read_bytes(), b"existing output")


# Pin the literal Sol40 route table independently of argparse or the detached gate.
_ROUTE_SCOPE = WorkerScope(
    address=RunAddress(factory_id="fixture", run_id=RemoteReceiverTests.RUN),
    resource_id=RemoteReceiverTests.RESOURCE,
    start_attempt_id=RemoteReceiverTests.ATTEMPT,
)
_ROUTE_TICKET = WorkerTicket(
    scope=_ROUTE_SCOPE, dispatch_id="2" * 32, pool="fixture", fingerprint="a" * 64
)
_ROUTE_CONFIRMATION = WorkerConfirmation(
    ticket=_ROUTE_TICKET, binding=WorkerBinding(node_id="work", handle="fixture", generation=0)
)
_ROUTE_EXPIRY = QuestionExpiry(
    run_id=_ROUTE_SCOPE.address.run_id,
    start_attempt_id=_ROUTE_SCOPE.start_attempt_id,
    question_id="fixture",
    dispatch_id=_ROUTE_TICKET.dispatch_id,
    epoch=0,
    kind="worker",
)
_ROUTE_COLLECT = CollectRequest(
    source=FactSource(
        address=_ROUTE_SCOPE.address,
        resource_id=_ROUTE_SCOPE.resource_id,
        start_attempt_id=_ROUTE_SCOPE.start_attempt_id,
    ),
    profile_id=None,
    collection=None,
    request_id="a" * 32,
    purpose="artifacts",
    window=ArtifactRange(0, 1),
)
_SOURCE_ONLY = {"preflight", "prepare-worktree", "prepare-managed-worktree", "prepare-shared"}
_ROUTES: dict[str, tuple[str, list[str | BaseModel]]] = {
    "preflight": ("preflight", ["fixture"]),
    "prepare-worktree": ("preflight", []),
    "prepare-managed-worktree": ("prepare_managed_worktree", []),
    "prepare-shared": ("prepare_shared", []),
    "prepare-docker": ("preflight", []),
    "remote-preflight": ("remote_preflight", []),
    "remote-run": ("start", ["fixture-checkpoint"]),
    "remote-grant": ("remote_grant", ["fixture", "attempt", "request", "digest"]),
    "export-git": ("export_detached_sandbox_git", ["base", "accepted", "bundle"]),
    "start": ("start", ["fixture-checkpoint"]),
    "remote-start": ("remote_start", ["fixture", "attempt"]),
    "observe": ("observe_view", []),
    "stop": ("stop", ["fixture", _ROUTE_SCOPE]),
    "collect": ("collect", [_ROUTE_COLLECT]),
    "question-expiry": ("question_expiry", [_ROUTE_EXPIRY]),
    "worktree-grant": ("worktree_grant", [_ROUTE_TICKET]),
    "worktree-confirm": ("worktree_confirm", [_ROUTE_CONFIRMATION]),
    "managed-answer": ("deliver_private_answer", [_ROUTE_SCOPE, "command"]),
    "managed-recover": ("recover_managed_receiver", [_ROUTE_SCOPE, "node", "dispatch"]),
    "run-check": ("run_detached_check", ["execution"]),
}


@pytest.fixture
def receiver_handlers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Mock]:
    observed = receiver_records.ObservationView(process="missing")
    results = {
        "observe_view": observed,
        "collect": CollectReceipt(request=_ROUTE_COLLECT.identity, sha256="a" * 64, size=10),
        "stop": observed,
        "question_expiry": ExpiryReceipt(command=_ROUTE_EXPIRY, applied=False),
        "worktree_grant": _ROUTE_TICKET,
        "worktree_confirm": _ROUTE_CONFIRMATION,
        "deliver_private_answer": receiver_records.AnswerDelivery(
            command_id="command", state="unknown"
        ),
        "recover_managed_receiver": receiver_records.RecoveryReceipt(
            scope=_ROUTE_SCOPE,
            state="requested",
            previous=receiver_records.Process(pid=123, started="fixture"),
        ),
    }
    handlers = {
        name: Mock(name=name, return_value=results.get(name))
        for name in {handler for handler, _ in _ROUTES.values()} | {"prepare_detached_container"}
    }
    for name, handler in handlers.items():
        [owner] = [
            module
            for module in (
                receiver_commands,
                receiver_lifecycle,
                receiver_prepare,
                receiver_read,
                receiver_transfer,
                receiver,
            )
            if hasattr(module, name)
        ]
        monkeypatch.setattr(owner, name, handler)
    return handlers


@pytest.mark.level("integration")
@pytest.mark.parametrize("detached", [False, True], ids=["source", "detached"])
@pytest.mark.parametrize("action", _ROUTES)
def test_receiver_entry_reaches_one_handler(
    action: str,
    detached: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    receiver_handlers: dict[str, Mock],
) -> None:
    directory = tmp_path / "receiver"
    handler_name, values = _ROUTES[action]
    argv = ["receiver"]
    detached_scope = Mock(return_value=nullcontext())
    monkeypatch.setattr(receiver, "_detached_receiver_scope", detached_scope)
    if detached:
        argv += ["--detached-runtime", "d" * 64]
    args = [item.model_dump_json() if isinstance(item, BaseModel) else item for item in values]
    monkeypatch.setattr(sys, "argv", [*argv, action, str(directory), *args])
    if detached and action in _SOURCE_ONLY:
        with pytest.raises(SystemExit) as failure:
            receiver.main()
        assert failure.value.code == 1
        assert capsys.readouterr() == ("", "Unsupported detached container receiver action\n")
        detached_scope.assert_not_called()
        assert not any(handler.called for handler in receiver_handlers.values())
    elif action == "run-check" and not detached:
        with pytest.raises(SystemExit) as failure:
            receiver.main()
        assert failure.value.code == 1
        assert capsys.readouterr() == ("", "Need one detached check execution ID\n")
        detached_scope.assert_not_called()
        assert not any(handler.called for handler in receiver_handlers.values())
    else:
        binding = Binding(
            run_id=_ROUTE_SCOPE.address.run_id,
            workspace=str(tmp_path),
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
        )
        monkeypatch.setattr(receiver, "read_binding", Mock(return_value=binding))
        if detached and action == "prepare-docker":
            handler_name = "prepare_detached_container"
        receiver.main()
        assert {name for name, handler in receiver_handlers.items() if handler.called} == {
            handler_name
        }
        called = receiver_handlers[handler_name]
        assert called.call_count == 1
        match action:
            case "prepare-docker" if detached:
                called.assert_called_once_with(binding)
            case "prepare-docker":
                called.assert_called_once_with(directory, None, managed=True)
            case "prepare-worktree":
                called.assert_called_once_with(directory, None, prepare_worktree=True)
            case "start":
                called.assert_called_once_with(directory, expected_previous=values[0])
            case "remote-run":
                called.assert_called_once_with(directory, remote=True, expected_previous=values[0])
            case "stop":
                called.assert_called_once_with(directory, values[0], scope=_ROUTE_SCOPE)
            case "observe":
                called.assert_called_once_with(directory, bound_closed=True, terminal=False)
            case "managed-answer":
                called.assert_called_once_with(directory, *values, installed=None)
            case "managed-recover":
                called.assert_called_once_with(
                    directory, _ROUTE_SCOPE, unstarted=("node", "dispatch"), automatic=False
                )
            case "export-git":
                called.assert_called_once_with(
                    directory, "d" * 64 if detached else None, values[0], list(values[1:])
                )
            case _:
                called.assert_called_once_with(directory, *values)
        output = capsys.readouterr()
        assert output.err == ""
        result = called.return_value
        if isinstance(result, BaseModel):
            assert output.out.endswith("\n")
            assert json.loads(output.out) == result.model_dump(mode="json")
        else:
            assert output.out == ("null\n" if action == "remote-start" else "")
        if detached:
            detached_scope.assert_called_once()
            assert detached_scope.call_args.args[0].action == action
        else:
            detached_scope.assert_not_called()
    assert not directory.exists()


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("options", "action", "args", "code", "error"),
    [
        ([], "unknown", [], 2, "invalid choice"),
        ([], "backup", [], 2, "invalid choice"),
        (["--detached-runtime", "d" * 64], "backup", [], 2, "invalid choice"),
        (["--owner-root", "owner"], "observe", [], 1, "Incomplete installed receiver selection"),
        (
            ["--detached-runtime", "digest", "--installation-home", "home"],
            "observe",
            [],
            1,
            "Conflicting receiver selections",
        ),
        ([], "remote-start", ["fixture"], 1, "requires resource and attempt IDs"),
        (
            [],
            "remote-grant",
            ["fixture", "attempt"],
            1,
            "requires resource, attempt, request and digest",
        ),
        ([], "question-expiry", ["{}", "extra"], 1, "requires one command"),
        ([], "stop", [], 1, "requires an owner reason"),
        ([], "stop", ["fixture", "{}", "{}"], 1, "only the bound Runtime identity"),
        ([], "worktree-grant", ["{}", "extra"], 1, "requires one ticket"),
        ([], "worktree-confirm", [], 1, "requires one receipt"),
        ([], "managed-answer", ["{}"], 1, "requires binding and command"),
        ([], "managed-recover", [_ROUTE_SCOPE.model_dump_json(), "node"], 1, "optional exact node"),
    ],
)
def test_receiver_entry_refuses_before_effect(
    options: list[str],
    action: str,
    args: list[str],
    code: int,
    error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    receiver_handlers: dict[str, Mock],
) -> None:
    directory = tmp_path / "receiver"
    detached_scope = Mock(side_effect=AssertionError("unexpected detached identity check"))
    monkeypatch.setattr(receiver, "_detached_receiver_scope", detached_scope)
    monkeypatch.setattr(sys, "argv", ["receiver", *options, action, str(directory), *args])

    with pytest.raises(SystemExit) as failure:
        receiver.main()
    assert failure.value.code == code
    stdout, stderr = capsys.readouterr()
    assert stdout == ""
    assert error in stderr
    if code == 2:
        assert set(re.findall(r"'([a-z-]+)'", stderr.split("choose from ", 1)[1])) == set(_ROUTES)
    assert "Traceback" not in stderr
    detached_scope.assert_not_called()
    assert not any(handler.called for handler in receiver_handlers.values())
    assert not directory.exists()


@pytest.mark.level("integration")
@pytest.mark.parametrize("entry", ["module", "runpy"])
def test_source_receiver_reads_bound_journal(
    entry: str, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    state = fixture.init()
    directory = tmp_path / "receiver"
    binding = Binding(
        run_id=state["run_id"],
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="fixture",
    )
    start = directory / "start.json"
    atomic_json(start, binding.model_dump())
    module = "factory.isolated_runs.receiver"
    command = (
        [sys.executable, "-m", module]
        if entry == "module"
        else [
            sys.executable,
            "-c",
            "import runpy, sys\n"
            f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)\n"
            "unused = {'factory.isolated_runs.docker', 'factory.isolated_runs.project',\n"
            "          'factory.isolated_runs.receiver_commands', 'factory.isolated_runs.receiver_prepare',\n"
            "          'factory.runtime.command_worker'}\n"
            "if sys.argv[1] == 'observe':\n"
            "    unused.add('factory.isolated_runs.receiver_transfer')\n"
            "assert not unused.intersection(sys.modules), unused.intersection(sys.modules)\n",
        ]
    )

    def invoke(*arguments: str, action: str = "observe") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, action, str(directory), *arguments],
            cwd=fixture.root,
            env={**os.environ, "PYTHONPATH": str(Path(receiver.__file__).parents[2])},
            capture_output=True,
            check=False,
            text=True,
        )

    active = invoke()
    assert active.returncode == 0 and active.stderr == ""
    payload = json.loads(active.stdout)
    assert payload["run_id"] == binding.run_id
    assert payload["journal_status"]["status"] == "active"
    assert payload["result"] is None
    assert payload["active_commands"] == []
    assert type(payload["abrupt_exit"]) is bool
    assert list(directory.iterdir()) == [start]
    assert fixture.ledger.read() == state

    source = FactSource(
        address=RunAddress(factory_id="route-fixture", run_id=binding.run_id),
        resource_id=str(fixture.root),
    )
    directory.chmod(0o700)
    name = f".factory/memory/history/{binding.run_id}/fixture"
    fixture.ledger.runs.store_artifact(
        fixture.root, binding.run_id, Artifact(name, "attachment", b"first body")
    )
    collect = CollectRequest(
        source=source,
        request_id="a" * 32,
        profile_id=None,
        collection=None,
        purpose="artifacts",
        window=ArtifactRange(0, 1),
    )
    collected = invoke(collect.model_dump_json(), action="collect")
    assert (collected.returncode, collected.stderr) == (0, "")
    receipt = CollectReceipt.model_validate_json(collected.stdout)
    with (directory / COLLECT_OUTPUT).open("rb") as stream:
        page = read_collected_artifacts(stream, collect, receipt)
        assert isinstance(page, ArtifactPage) and page.entries[0].descriptor.path == name
        assert stream.read() == b"first body"
    (directory / COLLECT_OUTPUT).unlink()

    fixture.ledger.archive("cancelled", "fixture closed")
    closed = invoke()
    assert closed.returncode == 0 and closed.stderr == ""
    payload = json.loads(closed.stdout)
    assert payload["journal_status"]["status"] == "cancelled"
    assert payload["result"] == {
        "outcome": "cancelled",
        "reason": "fixture closed",
        "accepted_sha": None,
    }
    assert list(directory.iterdir()) == [start]

    opening = ObservationRequest(source=source, next_fact=1, lease_ms=2_500)
    followed = invoke(*opening.arguments())
    assert (followed.returncode, followed.stderr) == (0, "")
    decoder = ObservationDecoder(opening)
    output = followed.stdout.encode()
    messages = [
        frame
        for offset in range(0, len(output), OBSERVATION_CHUNK_BYTES)
        for frame in decoder.feed(output[offset : offset + OBSERVATION_CHUNK_BYTES])
    ]
    decoder.finish(followed.returncode)
    view = next(frame for frame in messages if isinstance(frame, ViewFrame))
    assert view.payload.control.result is not None
    assert view.payload.control.result.outcome == "cancelled"
    pages = [frame.payload for frame in messages if isinstance(frame, PageFrame)]
    assert pages[0].start == 1 and pages[-1].facts[-1].kind == "archived"
    assert isinstance(messages[-1], EndFrame)
    malformed = invoke("--follow", '{"private-arg-canary":42')
    assert (malformed.returncode, malformed.stdout, malformed.stderr) == (
        1,
        "",
        "observation-invalid\n",
    )

    wrong = "run-000000000000"
    assert wrong != binding.run_id
    atomic_json(start, binding.model_copy(update={"run_id": wrong}).model_dump())
    refused = invoke()
    assert (refused.returncode, refused.stdout, refused.stderr) == (
        1,
        "",
        "Journal does not belong to the isolated run\n",
    )
    assert list(directory.iterdir()) == [start]
    assert fixture.ledger.read()["run_id"] == binding.run_id


@pytest.mark.level("integration")
def test_source_follow_does_not_skip_a_fact_that_exceeds_its_budget(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    state = fixture.init()
    directory = tmp_path / "receiver"
    binding = Binding(
        run_id=state["run_id"],
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="fixture",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    previous = len(state["events"])
    state["events"].extend(
        [
            {"at": 1.0, "event": "poll"},
            {"at": 2.0, "event": "task_checkout_reserved", "reason": "Ю" * 33_000},
            {"at": 3.0, "event": "poll"},
        ]
    )
    fixture.ledger.runs.save_progress(fixture.root, state, ())
    opening = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="route-fixture", run_id=binding.run_id),
            resource_id=str(fixture.root),
        ),
        next_fact=previous,
        lease_ms=2_500,
    )
    called = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "factory.isolated_runs.receiver",
            "observe",
            str(directory),
            *opening.arguments(),
        ],
        cwd=fixture.root,
        env={**os.environ, "PYTHONPATH": str(Path(receiver.__file__).parents[2])},
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert (called.returncode, called.stderr) == (1, b"observation-limit\n")
    decoder = ObservationDecoder(opening)
    frames = list(decoder.feed(called.stdout))
    (page,) = (frame.payload for frame in frames if isinstance(frame, PageFrame))
    assert page.start == previous and page.end == previous + 1
    assert not any(isinstance(frame, EndFrame) for frame in frames)
    assert fixture.ledger.read() == state


@pytest.mark.level("integration")
def test_stop_view_keeps_command_evidence_and_leaves_the_terminal_fact_for_closure(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    state = fixture.init()
    directory = tmp_path / "receiver"
    binding = Binding(
        run_id=state["run_id"],
        workspace=str(fixture.root),
        config_path=".factory/factory.yaml",
        mode="shared",
        task="fixture",
    )
    atomic_json(directory / "start.json", binding.model_dump())
    source = FactSource(
        address=RunAddress(factory_id="fixture", run_id=binding.run_id),
        resource_id=binding.workspace,
    )
    initial = receiver_read.read_fact_page(directory, source, 0)
    assert initial is not None
    wrong_scope = WorkerScope(
        address=source.address, resource_id=source.resource_id, start_attempt_id="a" * 32
    )
    with (
        patch.object(
            receiver_read,
            "project_ledger_fact",
            side_effect=AssertionError("stop projected Ledger facts"),
        ) as project,
        pytest.raises(ValueError, match="another Runtime binding"),
    ):
        receiver_lifecycle.stop(directory, "fixture stop", scope=wrong_scope)
    assert not (directory / "stop.json").exists()
    assert fixture.ledger.read() == state
    project.assert_not_called()
    with patch.object(
        receiver_read,
        "project_ledger_fact",
        side_effect=AssertionError("stop projected Ledger facts"),
    ) as project:
        compact = receiver_lifecycle.stop(directory, "fixture stop")
        assert receiver_lifecycle.stop(directory, "fixture stop") == compact
    project.assert_not_called()
    assert compact.result is not None and compact.result.outcome == "cancelled"
    assert compact.stop_applied
    assert "facts" not in compact.model_dump()
    tail = receiver_read.read_fact_page(directory, source, initial.head)
    assert tail is not None
    assert tail.start == initial.head and tail.end == tail.head
    assert tail.facts[-1].kind == "archived"
    with pytest.raises(ValueError, match="another Runtime binding"):
        receiver_read.read_fact_page(
            directory, source.model_copy(update={"resource_id": str(tmp_path)}), initial.head
        )


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("action", "args", "message"),
    [
        ("prepare-docker", ["override"], "Detached Docker preparation takes no override"),
        ("prepare-docker", [], "Wrong detached preparation route"),
        ("run-check", [], "Need one detached check execution ID"),
        ("run-check", ["execution"], "awaits the original OpenSandbox start receipt"),
        ("export-git", ["base", "accepted"], "OpenSandbox Git export differs from its binding"),
    ],
)
def test_receiver_checks_operation_after_detached_gate(
    action: str,
    args: list[str],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    binding = Binding(
        run_id=_ROUTE_SCOPE.address.run_id,
        workspace=str(tmp_path),
        config_path=".factory/factory.yaml",
        mode="container",
        opensandbox=True,
        task="fixture",
        worker_scope=_ROUTE_SCOPE,
        resource_id=_ROUTE_SCOPE.resource_id,
        start_attempt_id=_ROUTE_SCOPE.start_attempt_id,
        opensandbox_runtime_sha256="d" * 64,
    )
    startup = tmp_path / "start.json"
    atomic_json(startup, binding.model_dump())
    monkeypatch.setattr(
        sys, "argv", ["receiver", "--detached-runtime", "d" * 64, action, str(tmp_path), *args]
    )
    detached_scope = Mock(return_value=nullcontext())
    monkeypatch.setattr(receiver, "_detached_receiver_scope", detached_scope)
    with (
        patch.object(receiver_prepare, "prepare_detached_container") as prepare,
        patch.object(command_worker, "supervise") as check,
        patch("factory.isolated_runs.git_archive._write_bundle") as export,
        pytest.raises(SystemExit) as failure,
    ):
        receiver.main()
    assert failure.value.code == 1
    stdout, stderr = capsys.readouterr()
    assert stdout == ""
    assert message in stderr
    detached_scope.assert_called_once()
    prepare.assert_not_called()
    check.assert_not_called()
    export.assert_not_called()
    assert list(tmp_path.iterdir()) == [startup]
