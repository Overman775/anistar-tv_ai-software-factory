"""Verify bound usage, exact counter semantics and read-only pricing."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.database.sqlite import (
    sqlite_export_feed,
    sqlite_process_repository,
    sqlite_run_repository,
    workflow_db,
)
from factory.paths import FACTORY_ROOT
from factory.processes.improvement_usage import workflow_usage
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.runtime.observability.acpx_usage import (
    ArchiveUsage,
    Cost,
    Session,
    Usage,
    _managed_session_usage,
)
from factory.runtime.observability.acpx_usage import Attempt as AcpxAttempt
from factory.runtime.observability.epic_usage import calculate
from factory.runtime.observability.export_feed import (
    EpicObservation,
    ProcessUsageObservation,
    RunObservation,
)
from factory.runtime.observability.otlp_projection import project
from factory.runtime.observability.usage import Basis, Measurement, counters, validated_receipts
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("unit")
def test_codex_acp_reports_ordinary_input_separately_from_cache() -> None:
    usage = Usage(
        input_tokens=40, cache_read_input_tokens=50, cache_creation_input_tokens=10, output_tokens=5
    )
    normalized = counters(usage, "codex-acp-usage-v1")
    assert normalized["uncached_input_tokens"] == 40
    assert normalized["non_read_input_tokens"] == 50
    assert normalized["input_tokens"] == 100
    assert normalized["output_tokens"] == 5
    unavailable = counters(Usage(input_tokens=40, output_tokens=5), "codex-acp-usage-v1")
    assert unavailable["uncached_input_tokens"] == 40
    assert unavailable["non_read_input_tokens"] is None
    assert unavailable["cache_read_input_tokens"] is None
    assert unavailable["input_tokens"] is None


@pytest.mark.level("integration")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("second_session", "second_tokens", "expected_total"),
    [("author", 100, 150), ("author", 110, 50), ("distinct", 100, 250)],
)
def test_process_sql_uses_current_measured_rows_and_gaps(
    tmp_path: Path, reverse: bool, second_session: str, second_tokens: int, expected_total: int
) -> None:
    def attempt(dispatch: str, session: str, tokens: int, amount: int, currency: str) -> Attempt:
        receipt = Measurement.model_validate(
            {
                "session": session,
                "request": "same",
                "tokens": tokens,
                "cost": {"amount": amount, "currency": currency},
            }
        )
        return Attempt(
            role="worker",
            node="review",
            dispatch=dispatch,
            number=1,
            handle=session,
            status="done",
            evidence=[{"usage": receipt.model_dump(mode="json", exclude_none=True)}],
        )

    root = tmp_path.resolve()
    repo = sqlite_process_repository
    run = repo.create(
        root,
        ProcessRun(
            run_id="measured",
            process="self-improvement",
            subject={"project": "test"},
            definitions={},
            handlers={},
            state=ProcessState(phase="review"),
            revision=0,
        ),
    )
    stale = run.model_copy(deep=True)
    workers = [
        attempt("first", "author", 100, 0, "USD"),
        attempt("second", second_session, second_tokens, 0, "USD"),
    ]
    if reverse:
        workers.reverse()
    run.state.attempts = {"worker": workers, "review": [attempt("review", "review", 50, 1, "EUR")]}
    repo.save(root, run, "receive", "receive", "receive", {})
    saved = repo.get(root, run.run_id)
    assert len(list(saved.state.usage())) == 3
    result = calculate(sqlite_export_feed.read_epic(root, run.run_id, expected_project="test"))
    assert result.token_total == expected_total
    expected_author = [
        (
            "first" if second_session == "distinct" else None,
            "author",
            "same",
            None if second_tokens == 110 else 100,
            0.0,
            "USD",
        ),
    ]
    if second_session == "distinct":
        expected_author.append(("second", "distinct", "same", 100, 0.0, "USD"))
    expected = expected_author + [("review", "review", "same", 50, 1.0, "EUR")]
    uri = workflow_db.database_path(root).as_uri() + "?mode=ro"

    def sql() -> tuple[list[tuple[object, ...]], list[str], list[tuple[object, ...]]]:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
            return (
                db.execute(
                    """SELECT dispatch_id,session_key,request_id,reported_total_tokens,observed_cost,observed_currency
                    FROM factory_usage ORDER BY session_key,request_id"""
                ).fetchall(),
                [gap for (gap,) in db.execute("SELECT gap FROM factory_usage_gaps ORDER BY gap")],
                db.execute(
                    "SELECT source,amount,currency FROM factory_usage_costs ORDER BY session_key,request_id"
                ).fetchall(),
            )

    observed = [("observed", row[4], row[5]) for row in expected]
    assert sql() == (expected, list(result.gaps), observed)
    assert bool(result.gaps) == (second_tokens == 110)
    archive = saved.state.usage_archive
    assert len(archive) == len(result.lines) == len(expected)
    assert saved.state.usage_gaps == list(result.gaps)
    with pytest.raises(Invalid, match="advanced or closed"):
        repo.save(root, stale, "stale", "stale", "stale", {})
    assert repo.history(root, run.run_id)[-1]["request"] == "receive"
    repo.save(root, saved, "no-new-claims", "advance", "advance", {})
    saved = repo.get(root, run.run_id)
    assert saved.state.usage_archive == archive
    assert sql() == (expected, list(result.gaps), observed)
    saved.state.attempts.clear()
    repo.save(root, saved, "clear", "clear", "clear", {})
    cleared = repo.get(root, run.run_id)
    assert cleared.state.usage_archive == []
    assert cleared.state.usage_gaps == []
    assert sql() == ([], [], [])


def _complete_process_with_usage(
    root: Path, tokens: tuple[int, ...], initial_consent: bool, terminal_consent: bool
) -> str:
    repo = sqlite_process_repository
    with patch("factory.runtime.observability.export_policy.enabled", return_value=initial_consent):
        run = repo.create(
            root,
            ProcessRun(
                run_id="terminal-usage",
                process="self-improvement",
                subject={"project": "test"},
                definitions={},
                handlers={},
                state=ProcessState(phase="review"),
                revision=0,
            ),
        )
    run.state.attempts["worker"] = [
        Attempt(
            role="worker",
            node="review",
            dispatch=f"dispatch-{number}",
            number=number,
            handle="author",
            status="done",
            evidence=[{"usage": {"session": "author", "request": "same", "tokens": count}}],
        )
        for number, count in enumerate(tokens, 1)
    ]
    run.state.phase = "completed"
    run.state.terminal = "completed"
    with patch(
        "factory.runtime.observability.export_policy.enabled", return_value=terminal_consent
    ):
        repo.save(root, run, "finish", "finish", "finish", {})
    return run.run_id


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("tokens", "initial_consent", "terminal_consent", "expected_feed"),
    [
        pytest.param((100, 110), True, True, True, id="all-disputed"),
        pytest.param((), True, True, False, id="no-observations"),
        pytest.param((100, 110), False, True, False, id="opted-out-at-intake"),
        pytest.param((100, 110), True, False, False, id="revoked-before-close"),
    ],
)
def test_terminal_process_feed_tracks_raw_claims(
    tmp_path: Path,
    tokens: tuple[int, ...],
    initial_consent: bool,
    terminal_consent: bool,
    expected_feed: bool,
) -> None:
    run_id = _complete_process_with_usage(tmp_path, tokens, initial_consent, terminal_consent)
    saved = sqlite_process_repository.get(tmp_path, run_id)
    assert saved.state.terminal == "completed"
    assert saved.state.usage_archive == []
    gaps = ["Conflicting counters for one receipt"] if tokens else []
    assert saved.state.usage_gaps == gaps

    with workflow_db.database(tmp_path) as db:
        rows = db.execute("SELECT seq,kind,ref,eligible,event_id FROM telemetry_feed").fetchall()
        db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
        assert db.execute("SELECT run_id FROM factory_usage").fetchall() == []
        assert db.execute("SELECT gap FROM factory_usage_gaps").fetchall() == [
            (gap,) for gap in gaps
        ]
    if not expected_feed:
        assert rows == []
        return
    assert len(rows) == 1
    ((seq, kind, ref, eligible, event_id),) = rows
    assert (kind, ref, eligible, event_id) == (
        "process_usage",
        run_id,
        1,
        f"process-usage:{run_id}",
    )
    exported = sqlite_export_feed.next_event(tmp_path, 0, seq)
    assert exported is not None
    assert exported.sequence == seq
    assert exported.event_id == event_id
    assert sqlite_export_feed.next_event(tmp_path, seq, seq) is None
    observation = exported.observation
    assert isinstance(observation, ProcessUsageObservation)
    assert observation.native == list(saved.state.usage())
    assert tuple(item.receipt.tokens for item in observation.native) == tokens
    result = calculate(EpicObservation(run_id, "test", (), process=observation))
    assert result.lines == ()
    assert result.token_total is None
    assert list(result.gaps) == gaps


class ManagedUsageArchiveTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_receipts_keep_dispatch_scoped_requests_and_unknown_model_call_count(self) -> None:
        fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        state = fixture.init()
        session = Session(
            name="session",
            connection="codex-pilot",
            cwd=state["workspace"],
            attempts=[
                AcpxAttempt(
                    node_id="work",
                    dispatch_id=dispatch,
                    agent="author",
                    role="implementer",
                    transport="acp",
                )
                for dispatch in ("first", "second")
            ],
        )
        for dispatch in ("first", "second"):
            state["events"].append(
                {
                    "event": "pilot_worker_stopped",
                    "at": 1.0,
                    "handle": session.name,
                    "dispatch_id": dispatch,
                    "managed_acpx_usage": {
                        "collection": "ok",
                        "basis": "codex-acp-usage-v1",
                        "effective_model": "fixture-model",
                        "effective_effort": "medium",
                        "tool_calls": 2,
                        "model_calls": None,
                        "request_token_usage": {
                            "same-request": {"input_tokens": 4, "cache_read_input_tokens": 3},
                        },
                    },
                }
            )
        _managed_session_usage({(session.cwd, session.connection, session.name): session}, state)
        assert session.request_token_usage is not None
        self.assertEqual(
            set(session.request_token_usage), {"first:same-request", "second:same-request"}
        )
        for attempt in session.attempts:
            assert attempt.managed_usage is not None
            self.assertEqual(attempt.effective_effort, "medium")
            self.assertEqual(attempt.managed_usage.tool_calls, 2)
            self.assertIsNone(attempt.managed_usage.model_calls)


class UsageTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_scoped_counter_semantics_and_bounds(self) -> None:
        (result,) = validated_receipts(
            [
                {
                    "session": "thread",
                    "request": "turn",
                    "basis": "codex",
                    "scope": "turn",
                    "previous_usage": {
                        "input_tokens": 14,
                        "cached_input_tokens": 11,
                        "output_tokens": 5,
                    },
                    "usage": {
                        "input_tokens": 114,
                        "cached_input_tokens": 51,
                        "cache_write_input_tokens": 9,
                        "output_tokens": 15,
                        "reasoning_output_tokens": 6,
                    },
                }
            ]
        )
        parsed = counters(result.scoped(), result.basis)
        self.assertEqual(parsed["input_tokens"], 100)
        self.assertEqual(parsed["non_read_input_tokens"], 60)
        self.assertEqual(parsed["output_tokens"], 10)
        self.assertEqual(parsed["derived_total_tokens"], 110)
        self.assertIsNone(parsed["total_tokens"])
        self.assertIsNone(parsed["cache_creation_input_tokens"])
        self.assertIsNone(parsed["uncached_input_tokens"])
        self.assertIsNone(parsed["thought_tokens"])
        invalid = [
            [result.model_dump() | {"request": "overlap"}, result.model_dump()],
            [
                {
                    "session": "t",
                    "request": "p",
                    "scope": "turn",
                    "basis": "codex",
                    "usage": {"input_tokens": 1},
                    "previous_usage": {"input_tokens": 2},
                }
            ],
            [
                {
                    "session": "t",
                    "request": "p",
                    "basis": "otel",
                    "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2},
                }
            ],
            [{"session": "t", "request": "p", "usage": {"input_tokens": True}}],
            [{"session": "t", "request": "p", "usage": {"size": 100, "used": 20}}],
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validated_receipts(value)

    @pytest.mark.level("unit")
    def test_mixed_and_sparse_cumulative_windows_require_comparable_boundaries(self) -> None:
        turn = {
            "session": "thread",
            "scope": "turn",
            "basis": "codex",
            "request": "first",
            "previous_usage": {"input_tokens": 100, "output_tokens": 10},
            "usage": {"input_tokens": 160, "output_tokens": 20},
        }
        direct = {
            "session": "thread",
            "scope": "turn",
            "basis": "codex",
            "request": "direct",
            "usage": {"input_tokens": 20},
        }
        sparse = turn | {
            "request": "sparse",
            "previous_usage": {"input_tokens": 70, "thought_tokens": 0},
            "usage": {"input_tokens": 140, "thought_tokens": 0},
        }
        output_only = turn | {
            "request": "output",
            "previous_usage": {"output_tokens": 30, "thought_tokens": 0},
            "usage": {"output_tokens": 70, "thought_tokens": 0},
        }
        for rows in ([direct, turn], [sparse, output_only]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "disjoint"):
                validated_receipts(rows)
        later = turn | {
            "request": "later",
            "previous_usage": {"input_tokens": 160, "output_tokens": 20},
            "usage": {"input_tokens": 250, "output_tokens": 30},
        }
        self.assertEqual(len(validated_receipts([turn, later])), 2)

    @pytest.mark.level("integration")
    def test_read_only_sql_preserves_reported_process_totals_and_observed_cost(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        usage = {
            "usage": {
                "session": "bound",
                "request": "old",
                "tokens": 67,
                "cost": {"currency": "TEST", "amount": 0.13},
            }
        }
        old = Attempt(
            role="retro",
            node="review_sources",
            dispatch="old-ticket",
            number=1,
            handle="bound",
            evidence=[usage],
            status="done",
        )
        duplicate = old.model_copy(update={"dispatch": "retry", "number": 2})
        sqlite_process_repository.create(
            root,
            ProcessRun(
                run_id="old-run",
                process="meta-retro",
                subject={},
                definitions={},
                handlers={},
                revision=0,
                state=ProcessState(
                    phase="completed", terminal="completed", attempts={"retro": [old, duplicate]}
                ),
            ),
        )
        with workflow_db.database(root) as db:
            db.execute("UPDATE process_runs SET closed=1 WHERE run_id='old-run'")
        path = (root / workflow_db.DATABASE).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
            self.assertEqual(
                db.execute(
                    "SELECT reported_total_tokens,uncached_input_tokens FROM factory_usage"
                ).fetchall(),
                [(67, None)],
            )
            self.assertEqual(
                db.execute("SELECT source,amount,currency FROM factory_usage_costs").fetchall(),
                [("observed", 0.13, "TEST")],
            )

    @pytest.mark.level("e2e")
    def test_public_finish_to_archive_sql_and_otlp(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        run = f.init()["run_id"]
        f.start("write-label", "native-bound")
        report = f.report("write-label")
        saved = sqlite_run_repository.publish_input(f.root, "submission", report)
        file = f.root / "usage.json"
        first: dict[str, object] = {
            "session": "native-bound",
            "request": "response-1",
            "provider": "fixture-provider",
            "model": "fixture-model",
            "basis": "codex",
            "usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10},
        }
        recorded = first | {
            "request": "response-2",
            "basis": "claude",
            "usage": {
                "input_tokens": 2,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 1,
                "output_tokens": 4,
            },
            "cost": {"amount": 0, "currency": "fixture-currency"},
        }
        missing = first | {"request": "response-3", "usage": {"input_tokens": 4}}

        def finish(rows: list[dict[str, object]]) -> subprocess.CompletedProcess[str]:
            file.write_text(json.dumps(rows))
            return subprocess.run(
                [
                    str(FACTORY_ROOT / "tooling/bin/cli"),
                    "workflow",
                    "--workspace",
                    str(f.root),
                    "finish",
                    "write-label",
                    saved,
                    "--usage-file",
                    str(file),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=f.root,
            )

        refused = finish([first | {"session": "unrelated-session"}])
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("bound session", refused.stdout + refused.stderr)
        self.assertEqual(f.ledger.read()["nodes"]["write-label"]["status"], "running")
        rows = [first, first, recorded, missing]
        for completed in (finish(rows), finish(list(reversed(rows)))):
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            json.loads(completed.stdout)
        self.assertEqual(f.verify()["outcome"], "PASS")
        f.ledger.accept("accept-label")
        f.ledger.archive("completed", "Fixture workload")
        f.ledger.clean()
        observation = sqlite_export_feed.read_run(f.root, run)[0]
        assert isinstance(observation, RunObservation)
        self.assertEqual(len(observation.native), 3)
        usage = workflow_usage(observation)
        self.assertEqual(
            (usage["tokens"], usage["measured_requests"], usage["token_observations"]), (117, 2, 3)
        )
        self.assertEqual(
            usage["token_coverage"]["cache_read_input_tokens"], {"observed": 20, "observations": 2}
        )
        span = next(item for item in project(observation) if item.name == "factory.native.usage")
        values = {attr.key: attr.value for attr in span.attributes}
        self.assertEqual(values["gen_ai.usage.input_tokens"].int_value, 100)
        self.assertEqual(values["factory.usage.derived_total_tokens"].int_value, 110)
        self.assertNotIn("factory.usage.uncached_input_tokens", values)
        self.assertNotIn("factory.usage.cache_creation_input_tokens", values)

        path = (f.root / workflow_db.DATABASE).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
            db.execute(
                "INSERT INTO factory_usage_rates VALUES (?,?,?,?,?,?,?)",
                ("fixture-provider", "fixture-model", "fixture-currency", 3, 1, None, 4),
            )
            prices = db.execute(
                "SELECT request_id,source,amount FROM factory_usage_costs ORDER BY request_id"
            ).fetchall()
            self.assertEqual(
                prices,
                [
                    ("response-1", "estimated", 0.0003),
                    ("response-2", "observed", 0.0),
                    ("response-3", "unavailable", None),
                ],
            )
            db.execute("UPDATE factory_usage_rates SET cache_write_rate=5")
            self.assertEqual(
                db.execute(
                    "SELECT source FROM factory_usage_costs WHERE request_id='response-1'"
                ).fetchone(),
                ("unavailable",),
            )

    @pytest.mark.level("integration")
    def test_acpx_normalized_prompt_estimate_and_session_cost_are_separate(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        run = f.init()["run_id"]
        f.complete()
        state = f.ledger.read()
        ids = [state["nodes"][node]["dispatch_id"] for node in ("write-label", "verify-label")]
        attempts = [
            AcpxAttempt(
                node_id=node, dispatch_id=dispatch, agent=node, role="worker", transport="acp"
            )
            for node, dispatch in zip(("write-label", "verify-label"), ids, strict=True)
        ]
        raw = Usage(
            input_tokens=10,
            output_tokens=5,
            cache_read_input_tokens=40,
            cache_creation_input_tokens=3,
            thought_tokens=3,
            total_tokens=61,
        )
        basis: Basis = "opencode-acp-usage-v1"
        one = Session(
            name="shared-name",
            cwd="private-first",
            connection="fixture-bridge",
            acpx_record_id="first-record",
            usage_basis=basis,
            attempts=attempts,
            request_token_usage={"prompt": raw},
            normalized_usage={"prompt": counters(raw, basis)},
        )
        two = one.model_copy(
            update={
                "cwd": "private-second",
                "acpx_record_id": "second-record",
                "cumulative_cost": Cost(amount=0.12, currency="TEST"),
            }
        )
        unknown = one.model_copy(
            update={
                "cwd": "private-generic",
                "acpx_record_id": "generic-record",
                "usage_basis": "unknown",
                "normalized_usage": None,
                "request_token_usage": {
                    "snapshot-1": raw.model_copy(update={"total_tokens": 100}),
                    "snapshot-2": raw.model_copy(update={"total_tokens": 150}),
                },
            }
        )
        archive = ArchiveUsage(run_id=run, project_id="unit-fixture", sessions=[one, two, unknown])
        with patch("factory.runtime.workflow.telemetry.collect", return_value=archive.model_dump()):
            f.ledger.archive("completed", "Synthetic ACPX reports")
        record = sqlite_export_feed.read_run(f.root, run)[0]
        assert isinstance(record, RunObservation)
        usage = workflow_usage(record)
        self.assertEqual(
            (usage["tokens"], usage["measured_dispatches"], usage["unattributed_sessions"]),
            (122, 0, 3),
        )
        self.assertEqual(usage["token_coverage"]["reported_total_tokens"], {"observations": 2})
        trace = list(project(record))
        root = next(span for span in trace if span.name == "factory.run")
        bindings = {
            span.span_id: attr.value.string_value
            for span in trace
            if span.name in {"factory.attempt", "factory.acpx.assignment"}
            for attr in span.attributes
            if attr.key == "factory.dispatch.id"
        }
        spans = [span for span in trace if span.name == "factory.acpx.request.usage"]
        self.assertEqual(len({span.span_id for span in spans}), 4)
        self.assertEqual({span.parent_span_id for span in spans}, {root.span_id})
        normalized = []
        for detail in spans:
            self.assertEqual({bindings[link.span_id] for link in detail.links}, set(ids))
            attrs = {attr.key: attr.value for attr in detail.attributes}
            self.assertTrue(attrs["factory.usage.parent_missing"].bool_value)
            if "gen_ai.usage.input_tokens" in attrs:
                normalized.append(
                    (
                        attrs["gen_ai.usage.input_tokens"].int_value,
                        attrs["gen_ai.usage.output_tokens"].int_value,
                    )
                )
        self.assertEqual(normalized, [(53, 8), (53, 8)])
        self.assertNotIn("private-first", str(spans))
        path = (f.root / workflow_db.DATABASE).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
            db.execute("INSERT INTO factory_usage_rates VALUES ('provider','model','TEST',1,2,3,4)")
            db.execute(
                "INSERT INTO factory_usage_acpx_models "
                "SELECT run_id,session_key,request_id,'provider','model' FROM factory_usage"
            )
            self.assertEqual(
                db.execute(
                    "SELECT uncached_input_tokens,cache_read_input_tokens,reported_cache_read_input_tokens,"
                    "reported_cache_creation_input_tokens,reported_total_tokens "
                    "FROM factory_usage WHERE basis='unknown' ORDER BY request_id"
                ).fetchall(),
                [(None, None, 40, 3, 100), (None, None, 40, 3, 150)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT source,amount FROM factory_usage_costs ORDER BY source"
                ).fetchall(),
                [
                    ("estimated", 0.000131),
                    ("observed", 0.12),
                    ("observed_at_session", None),
                    ("unavailable", None),
                    ("unavailable", None),
                ],
            )


if __name__ == "__main__":
    unittest.main()
