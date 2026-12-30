"""Controls for deduplicated local usage through its persisted feed."""

import json
import sqlite3
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.cli import main
from factory.database.sqlite import (
    sqlite_export_feed,
    sqlite_process_repository,
    workflow_db,
)
from factory.isolated_runs.linux_supervisor import _codex_worker_usage
from factory.processes.improvement_usage import process_usage, receive, workflow_usage
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.runtime.observability.acpx_usage import (
    ArchiveUsage,
    Cost,
    ManagedUsageReceipt,
    Session,
)
from factory.runtime.observability.acpx_usage import Attempt as AcpxAttempt
from factory.runtime.observability.epic_usage import calculate
from factory.runtime.observability.export_feed import (
    CheckObservation,
    EpicObservation,
    ProcessUsageObservation,
    RunEvent,
    RunObservation,
)
from factory.runtime.observability.otlp_projection import project
from factory.runtime.observability.usage import (
    Charge,
    Measurement,
    NativeObservation,
    Usage,
    token_total,
    validated_receipts,
)
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def _run(
    run: str,
    project: str,
    status: str,
    native: list[NativeObservation],
    sessions: list[Session] | None = None,
) -> RunObservation:
    return RunObservation(
        run,
        project,
        status,
        None,
        [],
        [],
        {item.dispatch for item in native}
        | {attempt.dispatch_id for session in (sessions or []) for attempt in session.attempts},
        [],
        sessions or [],
        [],
        [],
        {},
        native,
    )


def _session(dispatch: str) -> Session:
    return Session(
        name="alias",
        cwd="/synthetic",
        connection="fixture",
        acpx_record_id="record",
        attempts=[
            AcpxAttempt(
                node_id="node",
                dispatch_id=dispatch,
                agent="worker",
                role="implementer",
                transport="acp",
                requested_model="configured-model",
            )
        ],
        request_token_usage={
            "legacy-prompt": Usage(input_tokens=45, output_tokens=5, total_tokens=50),
        },
        usage_basis="opencode-acp-usage-v1",
        cumulative_cost=Cost(amount=0.5, currency="TEST"),
        collection="ok",
    )


def _managed_response(thread: str, receipt_owner: str) -> Session:
    session = _session(receipt_owner)
    session.request_token_usage = None
    session.cumulative_cost = None
    session.attempts[0].managed_usage = ManagedUsageReceipt(
        collection="ok",
        acpSessionId=sha256(thread.encode()).hexdigest(),
        acpxRecordId=sha256(b"record").hexdigest(),
        basis="codex",
        counter_scope="model_response",
        request_token_usage={
            sha256(b"response").hexdigest(): Usage(input_tokens=80, output_tokens=20)
        },
    )
    return session


@pytest.mark.level("unit")
def test_otlp_does_not_export_ambiguous_native_and_managed_overlap() -> None:
    native = NativeObservation.from_receipt(
        "native", "writer", Measurement(session="thread", request="response", tokens=100)
    )
    record = _run(
        "root", "project", "completed", [native], [_managed_response("thread", "managed")]
    )
    for sequence, (kind, node, dispatch) in enumerate(
        [
            ("created", None, None),
            ("reserved", "writer", "native"),
            ("reserved", "writer", "managed"),
            ("archived", None, None),
        ],
        start=1,
    ):
        record.events.append(
            RunEvent(kind, sequence, node, dispatch, None, None, None, None, None, None, None)
        )
    spans = list(project(record))
    assert [span.name for span in spans] == [
        "factory.run",
        "factory.attempt",
        "factory.attempt",
        "factory.acpx.session",
        "factory.acpx.assignment",
        "factory.run.usage",
    ]
    summary = {item.key: item.value for item in spans[-1].attributes}
    assert "factory.usage.tokens" not in summary
    assert summary["factory.usage.coverage"].string_value == "partial"
    assert summary["factory.usage.measured_receipts"].int_value == 0
    accounting = calculate(EpicObservation(record.run, record.project, (record,)))
    assert accounting.token_total is None
    assert "Ambiguous session issuing scope" in accounting.gaps


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("shared_session", "empty_counters"),
    [(True, False), (False, False), (True, True)],
    ids=["shared-session", "record-alias", "null-only-counters"],
)
def test_failed_rollout_does_not_claim_verified_response(
    tmp_path: Path,
    shared_session: bool,
    empty_counters: bool,
) -> None:
    thread = "12345678-1234-1234-1234-123456789abc"
    verified = _managed_response(thread, "verified")
    unavailable = ManagedUsageReceipt.model_validate(
        _codex_worker_usage(
            tmp_path,
            {
                "acp_session_id": thread,
                "acpx_record_id": "record",
                "cumulative_cost": {"amount": 2, "currency": "USD"},
            },
            "/synthetic",
        )
    )
    assert unavailable.collection_error == "rollout_unavailable"
    assert unavailable.acpSessionId == sha256(thread.encode()).hexdigest()
    if empty_counters:
        unavailable = unavailable.model_copy(
            update={
                "collection": "ok",
                "collection_error": None,
                "request_token_usage": {
                    sha256(b"response").hexdigest(): Usage.model_validate(Usage().model_dump())
                },
            }
        )
    failed = _session("failed")
    failed.cumulative_cost = None
    failed.attempts[0].managed_usage = unavailable
    sessions = [verified]
    if shared_session:
        verified.attempts.extend(failed.attempts)
    else:
        sessions.append(failed)
    record = _run("run", "project", "completed", [], sessions)
    measured = calculate(EpicObservation(record.run, record.project, (record,)))
    assert measured.token_total == 100
    assert measured.gaps == ("Session usage collection is incomplete",)
    (response,) = [line for line in measured.lines if line.model_response]
    assert response.owners == {("run", "verified")}
    (charge,) = [line for line in measured.lines if line.charge]
    assert charge.owners == {("run", "failed")}
    assert charge.identity[0][0] == "acpx-billing"
    assert charge.charge == Charge(currency="USD", amount=2)


@pytest.mark.level("unit")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("billing", ["equal", "conflicting", "distinct"])
def test_managed_charge_resolves_at_the_acpx_billing_record(reverse: bool, billing: str) -> None:
    verified = _managed_response("thread", "verified")
    successful = verified.attempts[0].managed_usage
    assert successful is not None
    successful.cumulative_cost = Cost(amount=2, currency="USD")
    failed = _session("failed")
    failed.cumulative_cost = None
    failed.attempts[0].managed_usage = successful.model_copy(
        update={
            "collection": "unavailable",
            "collection_error": "rollout_unavailable",
            "request_token_usage": {},
            "acpxRecordId": (
                sha256(b"independent-record").hexdigest()
                if billing == "distinct"
                else successful.acpxRecordId
            ),
            "cumulative_cost": Cost(amount=3 if billing == "conflicting" else 2, currency="USD"),
        }
    )
    sessions = [verified, failed]
    if reverse:
        sessions.reverse()
    record = _run("run", "project", "completed", [], sessions)
    record.events.extend(
        RunEvent(
            "pilot_worker_stopped",
            sequence,
            "author",
            session.attempts[0].dispatch_id,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        for sequence, session in enumerate(sessions, start=1)
    )
    measured = calculate(EpicObservation(record.run, record.project, (record,)))
    assert measured.token_total == 100
    (response,) = [line for line in measured.lines if line.model_response]
    assert response.owners == {("run", "verified")}
    bills = [line for line in measured.lines if line.charge is not None]
    assert all(line.identity[0][0] == "acpx-billing" for line in bills)
    if billing == "conflicting":
        assert not bills
        assert "Conflicting measured costs" in measured.gaps
    elif billing == "equal":
        (bill,) = bills
        assert bill.charge == Charge(currency="USD", amount=2)
        assert bill.owners == {("run", "failed"), ("run", "verified")}
    else:
        assert len(bills) == 2
        assert all(bill.charge == Charge(currency="USD", amount=2) for bill in bills)
        assert {bill.owners for bill in bills} == {
            frozenset({("run", "failed")}),
            frozenset({("run", "verified")}),
        }


@pytest.mark.level("unit")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("identified_count", [1, 2])
def test_partial_acpx_billing_cannot_repeat_or_bridge_identified_records(
    reverse: bool, identified_count: int
) -> None:
    first = _managed_response("thread", "first")
    first_receipt = first.attempts[0].managed_usage
    assert first_receipt is not None
    first_receipt.cumulative_cost = Cost(amount=0, currency="USD")
    first.acpx_record_id = "record"
    first.cumulative_cost = Cost(amount=0, currency="USD")
    second = _managed_response("thread", "second")
    second_receipt = second.attempts[0].managed_usage
    assert second_receipt is not None
    second_receipt.acpxRecordId = sha256(b"another-record").hexdigest()
    second_receipt.cumulative_cost = Cost(amount=3, currency="USD")
    partial = _managed_response("thread", "partial")
    partial_receipt = partial.attempts[0].managed_usage
    assert partial_receipt is not None
    partial_receipt.acpxRecordId = None
    partial_receipt.cumulative_cost = Cost(amount=2, currency="USD")
    sessions = [first, second][:identified_count] + [partial]
    if reverse:
        sessions.reverse()
    record = _run("run", "project", "completed", [], sessions)
    measured = calculate(EpicObservation(record.run, record.project, (record,)))
    assert measured.token_total == 100
    assert measured.gaps == ("Ambiguous ACPX billing record identity",)
    bills = {
        (owner, line.charge.amount)
        for line in measured.lines
        if line.charge
        for _, owner in line.owners
    }
    expected = {("first", 0)}
    if identified_count == 2:
        expected.add(("second", 3))
    assert bills == expected
    assert sum(line.charge.amount for line in measured.lines if line.charge) == 3 * (
        identified_count - 1
    )


@pytest.mark.level("unit")
@pytest.mark.parametrize("boundary", ["checkout", "connection", "currency", "unknown"])
def test_partial_billing_without_identified_amount_in_its_scope(boundary: str) -> None:
    identified = _managed_response("thread", "identified")
    identified_receipt = identified.attempts[0].managed_usage
    assert identified_receipt is not None
    identified_receipt.cumulative_cost = Cost(
        amount=None if boundary == "unknown" else 3,
        currency="USD",
    )
    partial = _managed_response("thread", "partial")
    partial_receipt = partial.attempts[0].managed_usage
    assert partial_receipt is not None
    partial_receipt.acpxRecordId = None
    partial_receipt.cumulative_cost = Cost(
        amount=2,
        currency="EUR" if boundary == "currency" else "USD",
    )
    if boundary == "checkout":
        partial.cwd = "/other-checkout"
    if boundary == "connection":
        partial.connection = "other-connection"
    record = _run("run", "project", "completed", [], [identified, partial])
    measured = calculate(EpicObservation(record.run, record.project, (record,)))
    bills = {
        (owner, line.charge.currency, line.charge.amount)
        for line in measured.lines
        if line.charge
        for _, owner in line.owners
    }
    expected = {("partial", "EUR" if boundary == "currency" else "USD", 2)}
    if boundary != "unknown":
        expected.add(("identified", "USD", 3))
    assert bills == expected
    assert not measured.gaps


@pytest.mark.level("unit")
@pytest.mark.parametrize("same_binding", [True, False], ids=["exact-local", "uncertain-local"])
def test_unkeyed_billing_uses_the_exact_run_local_session(same_binding: bool) -> None:
    first, second = (_session(dispatch) for dispatch in ("first", "second"))
    for session in (first, second):
        session.acpx_record_id = None
        session.cumulative_cost = Cost(amount=2, currency="USD")
    if not same_binding:
        second.name = "another"
    record = _run("run", "project", "completed", [], [first, second])
    measured = calculate(EpicObservation(record.run, record.project, (record,)))
    bills = [line for line in measured.lines if line.charge is not None]
    if same_binding:
        (bill,) = bills
        assert bill.charge == Charge(currency="USD", amount=2)
        assert bill.owners == {("run", "first"), ("run", "second")}
        assert not measured.gaps
    else:
        assert not bills
        assert measured.gaps == ("Ambiguous ACPX billing record identity",)


@pytest.mark.level("integration")
def test_persisted_collector_receipts_with_partial_record_id(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    run = fixture.init()["run_id"]
    project_id = "unit-fixture"
    thread = "12345678-1234-1234-1234-123456789abc"
    checkout = str(fixture.root)
    home = tmp_path / "worker-home"
    directory = home / "codex/sessions/2026/12/25"
    directory.mkdir(parents=True)
    rollout = [
        {"type": "session_meta", "payload": {"id": thread, "cwd": checkout}},
        {
            "type": "token_usage_record",
            "payload": {
                "thread_id": thread,
                "response_id": "one",
                "usage": {"input_tokens": 90, "output_tokens": 10},
            },
        },
    ]
    (directory / f"rollout-fixture-{thread}.jsonl").write_text("\n".join(map(json.dumps, rollout)))
    common: dict[str, object] = {
        "acp_session_id": thread,
        "cumulative_cost": {"amount": 2, "currency": "USD"},
    }
    sessions = []
    for dispatch, raw in (
        ("verified", {**common, "acpx_record_id": "record"}),
        ("partial", common),
    ):
        receipt = ManagedUsageReceipt.model_validate(_codex_worker_usage(home, raw, checkout))
        assert receipt.collection == "ok"
        assert (receipt.acpxRecordId is not None) is (dispatch == "verified")
        session = _managed_response(thread, dispatch)
        session.cwd = checkout
        session.name = dispatch
        session.acpx_record_id = None
        session.attempts[0].managed_usage = receipt
        sessions.append(session)
    archive = ArchiveUsage(run_id=run, project_id=project_id, sessions=sessions)
    with patch(
        "factory.runtime.workflow.telemetry.collect", return_value=archive.model_dump(mode="json")
    ):
        fixture.ledger.archive("cancelled", "Synthetic usage fixture")
    measured = calculate(
        sqlite_export_feed.read_epic(fixture.root, run, expected_project=project_id)
    )
    assert measured.token_total == 100
    (bill,) = [line for line in measured.lines if line.charge is not None]
    assert bill.charge == Charge(currency="USD", amount=2)
    assert bill.owners == {(run, "verified")}
    assert measured.gaps == ("Ambiguous ACPX billing record identity",)


@pytest.mark.level("unit")
def test_shared_cumulative_session_counts_once_and_does_not_invent_a_split() -> None:
    first = Measurement(
        session="native-thread",
        request="turn-one",
        scope="turn",
        basis="codex",
        model="served-model",
        provider="served-provider",
        previous_usage=Usage(
            input_tokens=0, output_tokens=0, cache_read_input_tokens=0, total_tokens=0
        ),
        usage=Usage(
            input_tokens=1000, output_tokens=200, cache_read_input_tokens=700, total_tokens=1200
        ),
    )
    second = Measurement(
        session=first.session,
        request="turn-two",
        scope="turn",
        basis="codex",
        previous_usage=Usage(total_tokens=1200),
        usage=Usage(total_tokens=1400),
    )
    parent = ProcessUsageObservation(
        "parent",
        "self-improvement",
        "local",
        None,
        [],
        "completed",
        {"parent-1": "retro"},
    )
    completed = _run(
        "completed",
        "local",
        "completed",
        [],
        [_session("complete-1")],
    )
    cancelled = _run(
        "cancelled",
        "local",
        "cancelled",
        [
            NativeObservation.from_receipt("cancel-1", "author", first),
            NativeObservation.from_receipt("cancel-4", "author", first),
            NativeObservation.from_receipt("cancel-1", "author", second),
            NativeObservation.from_receipt(
                "cancel-2",
                "author",
                Measurement(session="other", request="legacy", tokens=30),
            ),
            NativeObservation.from_receipt(
                "cancel-3",
                "author",
                Measurement(
                    session="partial",
                    request="partial",
                    basis="codex",
                    usage=Usage(input_tokens=25),
                ),
            ),
        ],
        [_session("cancel-2")],
    )
    unrelated = _run(
        "unrelated",
        "foreign",
        "completed",
        [
            NativeObservation.from_receipt(
                "cancel-1", "author", first.model_copy(update={"tokens": 99999})
            )
        ],
    )
    result = calculate(
        EpicObservation(
            "parent",
            "local",
            (completed, cancelled, unrelated),
            process=parent,
        )
    )

    assert result.outcomes == {
        "parent": "completed",
        "completed": "completed",
        "cancelled": "cancelled",
    }
    # The cancelled trial's repeated 1,200 and delta 1,400 − 1,200, plus
    # one 50-token shared ACP prompt and one 30-token total-only receipt.
    assert result.token_total == 1200 + 200 + 50 + 30
    assert result.tokens_by_outcome == {"completed": None, "cancelled": 1430}
    assert result.shared_sessions == 2
    assert len(result.unallocated) == 3  # shared turn, prompt and session charge
    line = next(
        line for line in result.lines if line.identity[-1] == sha256(b"turn-one").hexdigest()
    )
    assert line.counters["input_tokens"] == 1000
    assert line.counters["cache_read_input_tokens"] == 700
    assert line.attribution.model == "served-model"
    assert line.attribution.provider == "served-provider"
    assert line.attribution.role is None
    assert [line.charge.amount for line in result.lines if line.charge] == [0.5]
    assert all(line.attribution.model != "configured-model" for line in result.lines)
    assert workflow_usage(cancelled)["tokens"] == 1480


@pytest.mark.level("unit")
def test_managed_cumulative_charge_and_unverified_native_overlap() -> None:
    record = _run(
        "root",
        "local",
        "completed",
        [
            NativeObservation.from_receipt(
                "native",
                "worker",
                Measurement(
                    session="thread",
                    request="response",
                    tokens=1200,
                    cost=Charge(currency="TEST", amount=0.6),
                ),
            )
        ],
    )
    session = _session("managed-1")
    session.request_token_usage = None
    session.cumulative_cost = None
    session.attempts[0].managed_usage = ManagedUsageReceipt(
        collection="ok",
        acpSessionId=sha256(b"thread").hexdigest(),
        basis="codex",
        counter_scope="model_response",
        request_token_usage={
            sha256(b"response").hexdigest(): Usage(input_tokens=1000, output_tokens=200),
        },
        cumulative_cost=Cost(currency="TEST", amount=1.2),
        tool_calls=99,
    )
    session.attempts.append(
        session.attempts[0].model_copy(
            update={
                "dispatch_id": "managed-2",
                "managed_usage": session.attempts[0].managed_usage.model_copy(
                    update={"cumulative_cost": Cost(currency="TEST", amount=1.5)}
                ),
            }
        )
    )
    record.current_dispatches.update({"managed-1", "managed-2"})
    record.sessions.append(session)
    record.events.extend(
        [
            RunEvent(
                "pilot_worker_stopped",
                at,
                "worker",
                dispatch,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            )
            for at, dispatch in enumerate(("managed-1", "managed-2"), start=1)
        ]
    )
    source = EpicObservation("root", "local", (record,))
    unknown = calculate(source)
    assert unknown.token_total is None
    assert "Ambiguous session issuing scope" in unknown.gaps
    result = calculate(
        replace(
            source,
            runs=(replace(record, native=[]),),
        )
    )
    assert result.token_total == 1200
    assert result.model_responses == 1
    assert [line.charge.amount for line in result.lines if line.charge] == [1.5]
    assert len(result.unallocated) == 2


@pytest.mark.level("unit")
def test_reset_within_a_bound_window_does_not_guess_a_new_counter_epoch() -> None:
    with pytest.raises(ValueError):
        validated_receipts(
            [
                {
                    "session": "thread",
                    "request": "turn",
                    "scope": "turn",
                    "basis": "codex",
                    "previous_usage": {"total_tokens": 1200},
                    "usage": {"total_tokens": 20},
                }
            ]
        )


@pytest.mark.level("unit")
def test_elapsed_is_not_sum_and_unstarted_repair_decision_is_not_work() -> None:
    def ev(
        kind: str,
        at: float,
        node: str | None = None,
        dispatch: str | None = None,
        *,
        role: str | None = None,
        repair: bool = False,
    ) -> RunEvent:
        return RunEvent(
            kind,
            at,
            node,
            dispatch,
            None,
            None,
            role,
            None,
            None,
            None,
            None,
            task="task",
            repair_node=node if repair else None,
        )

    item = _run("root", "local", "completed", [])
    item.events.extend(
        [
            ev("created", 10),
            ev("reserved", 11, "author", "first", role="implementer"),
            ev("reserved", 12, "judge", "judge", role="judge"),
            ev("finished", 15, "author", "first"),
            ev("correction_decided", 15, "author", repair=True),
            ev("reserved", 16, "author", "repair", role="implementer"),
            ev("finished", 18, "judge", "judge"),
            ev("finished", 19, "author", "repair"),
            ev("correction_decided", 19, "author", repair=True),
            ev("accepted", 19, "accept"),
            ev("accepted", 20, "accept"),
            ev("archived", 20),
        ]
    )
    item.checks.append(CheckObservation("command", "verify", "verify", "target", 12, 14, "PASS", 0))
    result = calculate(EpicObservation("root", "local", (item,)))
    assert result.repairs == {("root", "repair")}
    assert result.accepted_tasks == {("root", "task")}
    assert result.commands == {("root", "command")}
    assert result.attempt_time.seconds == 13
    assert result.elapsed.seconds == 10
    assert result.command_time.seconds == 2
    assert result.model_responses is None


class EpicSnapshotTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_reads_complete_and_partial_in_one_read_only_snapshot(self) -> None:
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        child = fixture.init()["run_id"]
        receipt = Measurement(session="bound", request="response", tokens=11)
        parent = ProcessRun(
            run_id="self-improvement-fixture",
            process="self-improvement",
            subject={"project": "unit-fixture"},
            definitions={},
            handlers={},
            state=ProcessState(
                phase="child",
                facts={"child": {"run_id": child}},
                attempts={
                    "retro": [
                        Attempt(
                            role="retro",
                            node="retro",
                            dispatch="parent",
                            number=1,
                            handle="bound",
                            status="done",
                            evidence=[{"usage": receipt.model_dump(exclude_none=True)}],
                        )
                    ],
                },
            ),
            revision=0,
        )
        fixture.start("write-label", "bound")
        fixture.ledger.finish("write-label", fixture.report("write-label"), usage=[receipt])
        sqlite_process_repository.create(fixture.root, parent)
        sqlite_process_repository.create(
            fixture.root,
            parent.model_copy(
                update={"run_id": "self-improvement-foreign", "subject": {"project": "elsewhere"}}
            ),
        )
        real_connect = sqlite3.connect
        workflow_uri = (fixture.root / workflow_db.DATABASE).resolve().as_uri()
        connections: list[tuple[str, sqlite3.Connection]] = []
        commands: list[str] = []

        def connect(database: str, *, uri: bool, timeout: float = 5) -> sqlite3.Connection:
            assert uri
            db = real_connect(database, uri=uri, timeout=timeout)
            if database == workflow_uri + "?mode=ro":
                db.set_trace_callback(commands.append)
            connections.append((database, db))
            return db

        def read(expected: str) -> int:
            before = (fixture.root / workflow_db.DATABASE).read_bytes()
            commands.clear()
            connections.clear()
            with patch("sqlite3.connect", side_effect=connect):
                result = calculate(
                    sqlite_export_feed.read_epic(
                        fixture.root, parent.run_id, expected_project="unit-fixture"
                    )
                )
            assert result.outcomes == {parent.run_id: "active", child: expected}
            assert result.token_total is None
            assert "Ambiguous session issuing scope" in result.gaps
            assert [uri for uri, _ in connections] == [
                workflow_uri + "?mode=ro",
                workflow_uri + "?mode=ro",
            ]
            assert sum(sql == "BEGIN" for sql in commands) == 2
            assert not any(
                sql.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE", "CREATE", "ATTACH"))
                for sql in commands
            )
            assert not any(
                "telemetry_offsets" in sql and sql.startswith("SELECT") for sql in commands
            )
            for _, connection in connections:
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    connection.execute("SELECT 1")
            assert (fixture.root / workflow_db.DATABASE).read_bytes() == before
            return sum(sql.lstrip().upper().startswith("SELECT") for sql in commands)

        partial_reads = read("active")
        fixture.ledger.archive("cancelled", "Synthetic trial cancelled")
        complete_reads = read("cancelled")
        assert 0 < partial_reads <= complete_reads < 55
        foreign = sqlite_export_feed.read_epic(
            fixture.root,
            "self-improvement-foreign",
            expected_project="elsewhere",
        )
        with pytest.raises(LookupError, match="authorized project"):
            sqlite_export_feed.read_epic(fixture.root, child, expected_project="elsewhere")
        assert not foreign.runs
        assert foreign.gaps


@pytest.mark.level("unit")
@pytest.mark.parametrize("legacy_archive", [False, True])
def test_acpx_record_identity_deduplicates_when_provider_session_is_missing(
    legacy_archive: bool,
) -> None:
    active = _session("active-attempt")
    cancelled = _session("cancelled-attempt")
    for session in (active, cancelled):
        session.cumulative_cost = None
        if session is active and legacy_archive:
            continue
        session.acpx_record_id = None
        session.name = session.attempts[0].dispatch_id
        session.attempts[0].managed_usage = ManagedUsageReceipt(
            collection="ok",
            acpxRecordId=sha256(b"record").hexdigest(),
            counter_scope="acp_request",
            request_token_usage={
                sha256(b"legacy-prompt").hexdigest(): Usage(
                    input_tokens=45, output_tokens=5, total_tokens=50
                ),
            },
        )
    result = calculate(
        EpicObservation(
            "active",
            "local",
            (
                _run("active", "local", "active", [], [active]),
                _run("cancelled", "local", "cancelled", [], [cancelled]),
            ),
        )
    )

    assert result.token_total == 50
    assert result.shared_sessions == 1
    assert len(result.unallocated) == 1


@pytest.mark.level("unit")
def test_unknown_managed_prompt_layout_remains_reported_only_in_workflow_usage() -> None:
    session = _session("dispatch")
    session.usage_basis = "unknown"
    session.attempts[0].managed_usage = ManagedUsageReceipt(
        collection="ok",
        acpxRecordId=sha256(b"record").hexdigest(),
        counter_scope="acp_request",
        request_token_usage={"request": Usage(total_tokens=50)},
    )
    result = workflow_usage(_run("run", "local", "active", [], [session]))

    assert result["tokens"] is None
    assert result["measured_requests"] == result["measured_dispatches"] == 0
    assert result["token_coverage"] == {"reported_total_tokens": {"observations": 1}}


@pytest.mark.level("integration")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_process_report_claims_survive_sqlite_restart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], reverse: bool, conflict: bool
) -> None:
    attempts = [
        Attempt(role="retro", node="retro", dispatch=name, number=index, handle="1")
        for index, name in enumerate(("first", "second"), 1)
    ]
    checked = Attempt(role="judge", node="judge", dispatch="review", number=1, handle="review")
    run = ProcessRun(
        run_id="process-usage-claims",
        process="self-improvement",
        subject={"project": "unit-fixture"},
        definitions={},
        handlers={},
        state=ProcessState(phase="review", attempts={"retro": attempts, "judge": [checked]}),
        revision=0,
    )
    sqlite_process_repository.create(tmp_path, run)
    inputs = [
        (
            attempts[0],
            Measurement(
                session="1",
                request="1",
                tokens=100,
                provider="irrelevant",
                cost=Charge(currency="USD", amount=0),
            ),
        ),
        (
            attempts[1],
            Measurement(
                session="1",
                request="1",
                tokens=110 if conflict else 100,
                provider="other-label",
                cost=Charge(currency="USD", amount=0),
            ),
        ),
    ]
    if reverse:
        inputs.reverse()
    for attempt, receipt in inputs:
        receive(attempt, [receipt], run)
        receive(attempt, [receipt], run)
        with pytest.raises(ValueError, match="Conflicting usage"):
            receive(attempt, [receipt.model_copy(update={"tokens": 111})], run)
    receive(
        checked,
        [
            Measurement(
                session="review",
                request="1",
                tokens=50,
                cost=Charge(currency="EUR", amount=1),
            )
        ],
        run,
    )
    sqlite_process_repository.save(tmp_path, run, "save", "report", "report", {})
    saved = sqlite_process_repository.get(tmp_path, run.run_id)
    raw = list(saved.state.usage())
    assert [(row.dispatch, row.receipt.tokens) for row in raw] == [
        ("first", 100),
        ("second", 110 if conflict else 100),
        ("review", 50),
    ]
    assert len(saved.state.usage_archive) == 2
    assert (
        main(["telemetry", "show", "--workspace", str(tmp_path), "--run", run.run_id, "--json"])
        == 0
    )
    timeline = json.loads(capsys.readouterr().out)["observations"]
    assert timeline[0]["attributes"]["factory.usage.coverage"] == (
        "partial" if conflict else "complete"
    )
    details = [item["attributes"] for item in timeline if item["name"] == "factory.native.usage"]
    values = sorted(
        item["factory.usage.total_tokens"]
        for item in details
        if "factory.usage.total_tokens" in item
    )
    assert values == ([50] if conflict else [50, 100])
    assert {
        item["factory.cost.currency"]: item["factory.cost.amount"]
        for item in details
        if "factory.cost.amount" in item
    } == {"USD": 0, "EUR": 1}
    source = sqlite_export_feed.read_epic(tmp_path, run.run_id, expected_project="unit-fixture")
    assert source.process is not None
    assert source.process.native == raw
    result = calculate(source)
    summary = process_usage(saved)
    assert result.token_total == summary["tokens"] == (50 if conflict else 150)
    assert bool(result.gaps) is conflict
    assert summary["measured_dispatches"] == 1
    assert summary["total_dispatches"] == 3
    assert summary["costs"] == {
        "USD": {"amount": 0.0, "observations": 1, "measured_dispatches": 0},
        "EUR": {"amount": 1.0, "observations": 1, "measured_dispatches": 1},
    }
    assert all(line.attribution.provider is None for line in result.unallocated)


@pytest.mark.level("unit")
def test_native_provider_labels_do_not_prove_external_issuer() -> None:
    receipt = Measurement(session="1", request="1", tokens=100, provider="same-label")
    record = _run(
        "run",
        "project",
        "completed",
        [
            NativeObservation.from_receipt("a", "author", receipt),
            NativeObservation.from_receipt(
                "b", "author", receipt.model_copy(update={"provider": "another-label"})
            ),
            NativeObservation.from_receipt(
                "c",
                "review",
                Measurement(session="review", request="1", tokens=50),
            ),
        ],
    )
    shared = calculate(EpicObservation("run", "project", (record,)))
    assert shared.token_total == 150
    (line,) = shared.unallocated
    assert line.owners == {("run", "a"), ("run", "b")}
    assert token_total(line.counters) == 100
    assert line.attribution.provider is None


@pytest.mark.level("unit")
def test_overlapping_native_windows_leave_only_disjoint_measurements() -> None:
    observations = [
        NativeObservation.from_receipt(
            "bound",
            "author",
            Measurement(
                session="one",
                request=request,
                scope="turn",
                basis="codex",
                previous_usage=Usage(total_tokens=start),
                usage=Usage(total_tokens=end),
            ),
        )
        for request, start, end in [("a", 0, 100), ("b", 90, 120), ("safe", 120, 170)]
    ]
    measured = calculate(
        EpicObservation("run", "project", (_run("run", "project", "completed", observations),))
    )
    assert measured.token_total == 50
    assert measured.gaps == ("Cumulative windows overlap or a reset has no new session identity",)


@pytest.mark.level("unit")
def test_conflicting_reported_total_cannot_reenter_through_derived_counters() -> None:
    original = Measurement(
        session="one",
        request="one",
        basis="codex",
        usage=Usage(input_tokens=80, output_tokens=20, thought_tokens=5, total_tokens=100),
    )
    record = _run(
        "run",
        "project",
        "completed",
        [
            NativeObservation.from_receipt("a", "author", original),
            NativeObservation.from_receipt(
                "b", "author", original.model_copy(update={"usage": Usage(total_tokens=110)})
            ),
            NativeObservation.from_receipt(
                "d",
                "author",
                original.model_copy(update={"usage": Usage(input_tokens=80, output_tokens=20)}),
            ),
            NativeObservation.from_receipt(
                "c",
                "author",
                original.model_copy(
                    update={
                        "request": "zero",
                        "usage": Usage(
                            input_tokens=0,
                            output_tokens=0,
                            total_tokens=0,
                            cache_read_input_tokens=0,
                            cache_creation_input_tokens=0,
                            thought_tokens=0,
                        ),
                    }
                ),
            ),
        ],
    )
    measured = calculate(EpicObservation("run", "project", (record,)))
    assert measured.token_total == 0
    assert "Conflicting counters for one receipt" in measured.gaps
    (zero,) = [line for line in measured.lines if token_total(line.counters) == 0]
    assert zero.counters["cache_read_input_tokens"] == 0
    assert zero.counters["cache_creation_input_tokens"] == 0
    assert zero.counters["thought_tokens"] == 0
