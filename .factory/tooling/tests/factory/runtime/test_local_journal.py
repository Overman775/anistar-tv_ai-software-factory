from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from factory.database.sqlite import sqlite_diagnostic_journal as journal
from factory.database.sqlite import workflow_db
from factory.diagnostics.diagnostic_journal import JournalBusy, LogRow
from factory.diagnostics.events import event
from factory.diagnostics.records import (
    EVENTS,
    JOURNAL_RECORD,
    OPERATIONS,
    decode_record,
    valid_record,
)
from factory.logging_config import diagnostic_operation, finish, initialize
from factory.paths import TOOLING_ROOT
from factory.runtime import command_worker, graph_inputs
from factory.runtime.contracts import State
from factory.runtime.knowledge.cli import command_parser
from factory.runtime.run_journal import _log_transition
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.state_io import parse_report, parse_report_draft
from factory.runtime.workflow_cli import build_parser
from factory.runtime.workflow_core import Invalid
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite


def _run_cli(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    group = "checks" if args[0] == "run" else "workflow"
    return subprocess.run(
        [*CLI, group, "--workspace", str(workspace), *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.level("unit")
class DiagnosticParserTests(unittest.TestCase):
    def test_parsed_workflow_and_lesson_actions_have_diagnostic_names(self) -> None:
        for parser, prefix in (
            (build_parser(), ""),
            (build_parser(checks=True), ""),
            (command_parser(), "lessons."),
        ):
            actions = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
            names = {
                prefix + (sub.get_default("action") or name)
                for name, sub in actions.choices.items()
                if name not in {"diagnostics", "explain"}
            }
            if "lessons.search" in names:
                names.remove("lessons.search")
                names.add("lessons.search_lessons")
            self.assertLessEqual(names, OPERATIONS)


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "name", ["review_reserved", "review_linked", "unregistered_diagnostic_event"]
)
def test_review_transition_journal_allowlist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    state = cast(
        State,
        {
            "run_id": "run-123456789abc",
            "graph": {"nodes": [{"id": "verifier-repair", "task": "repair"}]},
            "nodes": {"verifier-repair": {}},
        },
    )
    invocation = initialize(tmp_path, "review-sync", store=journal)
    assert invocation.handler is not None
    invocation_id = invocation.handler.invocation_id
    _log_transition(
        state, name, {"node": "verifier-repair", "request_id": "secret", "handoff": "private"}
    )
    finish(invocation)
    stderr = capsys.readouterr().err
    with closing(sqlite3.connect(journal.database_path(tmp_path))) as db:
        rows = db.execute(
            "SELECT payload FROM records WHERE invocation_id = ?", (invocation_id,)
        ).fetchall()
    if name == "unregistered_diagnostic_event":
        assert rows == []
        assert "Factory diagnostics unavailable" in stderr
    else:
        assert stderr == ""
        (raw,) = rows
        record = json.loads(raw[0])
        assert record["event"] == name
        assert record["operation"] == "review-sync"
        assert record["invocation_id"] == invocation_id
        assert record["run_id"] == state["run_id"]
        assert record["task_id"] == "repair"
        assert record["node_id"] == "verifier-repair"
        assert "secret" not in raw[0] and "private" not in raw[0]


@pytest.mark.level("integration")
def test_zero_wait_diagnostic_append_handles_cold_and_changed_witnesses(tmp_path: Path) -> None:
    journal.prepare(tmp_path)
    path = journal.database_path(tmp_path)
    rows = [LogRow(f"append-{index}", None, None) for index in range(65)]
    after_commit = LogRow("after commit", None, None)
    writer_code = r"""
import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1], timeout=0)) as db, db:
    db.execute("BEGIN EXCLUSIVE")
    print("locked", flush=True)
    assert sys.stdin.readline() == "commit\n"
    db.execute("INSERT INTO records(payload) VALUES('independent writer')")
"""
    with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens:
        for row in rows:
            journal.append(tmp_path, "fixture", [row], 0)
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", writer_code, str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as writer:
            try:
                assert writer.stdout is not None
                assert writer.stdout.readline() == "locked\n"
                assert set(path.parent.iterdir()) == {path}
                with pytest.raises(JournalBusy) as busy:
                    journal.append(tmp_path, "fixture", [after_commit], 0)
                cause = busy.value.__cause__
                assert isinstance(cause, sqlite3.OperationalError)
                assert cause.sqlite_errorcode == sqlite3.SQLITE_BUSY
                assert set(path.parent.iterdir()) == {path}
                _, stderr = writer.communicate("commit\n", timeout=5)
                assert writer.returncode == 0, stderr
            finally:
                if writer.poll() is None:
                    writer.kill()
        journal.append(tmp_path, "fixture", [after_commit], 0)

    original_opens = [call for call in opens.call_args_list if call.args[0] != ":memory:"]
    assert [call.kwargs["timeout"] for call in original_opens] == [0] * (2 * len(rows) + 3)
    assert journal.snapshot(tmp_path) == [
        *(row.payload for row in rows),
        "independent writer",
        after_commit.payload,
    ]


@pytest.mark.level("integration")
class JournalFailureTests(unittest.TestCase):
    def test_source_drift_has_safe_error_code(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        (fixture.root / "request.md").write_text("source")
        fixture.g["sources"]["request"] = {
            "path": "request.md",
            "acceptance": fixture.g["sources"]["request"]["acceptance"],
        }
        fixture.init()
        state = fixture.ledger.read()
        state["graph"]["sources"]["request"]["snapshot"] = "changed secret-canary"
        overwrite(fixture.ledger, state)
        result = _run_cli(
            fixture.root,
            "claim",
            "write-label",
            "--ticket",
            assignment_ticket(state["run_id"], 1, "write-label", 1),
        )
        self.assertEqual(1, result.returncode)
        self.assertEqual("", result.stdout)
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        assert match is not None
        page = _run_cli(fixture.root, "diagnostics", "--invocation", match.group(1))
        self.assertEqual(0, page.returncode, page.stderr)
        record = json.loads(page.stdout)["records"][0]
        self.assertEqual(record["error_code"], "SOURCE_DRIFT")
        self.assertNotIn("secret-canary", page.stdout)

    def test_finish_failure_identifies_only_a_validated_dispatch(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        source = fixture.root / "request.md"
        source.write_text("source")
        fixture.g["sources"]["request"] = {
            "path": source.name,
            "acceptance": fixture.g["sources"]["request"]["acceptance"],
        }
        fixture.init()
        node = "write-label"
        fixture.start(node)
        report = fixture.report(node)
        state = fixture.ledger.read()
        state["graph"]["sources"]["request"]["snapshot"] = "corrupt"
        overwrite(fixture.ledger, state)

        report_id = graph_inputs.publish_report(
            fixture.root, parse_report({**report, "dispatch_id": "0" * 32})
        )
        stale = _run_cli(fixture.root, "finish", node, report_id)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("Stale report identity", stale.stderr)
        invocation = re.search(r"invocation: ([a-f0-9]+)", stale.stderr)
        assert invocation is not None
        stale_page = _run_cli(fixture.root, "diagnostics", "--invocation", invocation.group(1))
        self.assertEqual(stale_page.returncode, 0, stale_page.stderr)
        self.assertNotIn("dispatch_id", json.loads(stale_page.stdout)["records"][0])

        report_id = graph_inputs.publish_report(fixture.root, parse_report(report))
        drift = _run_cli(fixture.root, "finish", node, report_id)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("SOURCE_DRIFT", drift.stderr)

        dispatch = report["dispatch_id"]
        page = _run_cli(fixture.root, "diagnostics", "--dispatch", dispatch)
        self.assertEqual(page.returncode, 0, page.stderr)
        records = json.loads(page.stdout)["records"]
        self.assertEqual(
            [(record["event"], record["error_code"], record["dispatch_id"]) for record in records],
            [("operation_failed", "SOURCE_DRIFT", dispatch)],
        )
        self.assertEqual(fixture.ledger.read()["nodes"][node]["status"], "running")


@pytest.mark.level("integration")
class JournalCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        self.fixture.init()
        self.root = self.fixture.root
        self.run_id = self.fixture.ledger.read()["run_id"]

    def cli(self, *args: str, workspace: Path | None = None) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("claim", "write-label"):
            args = (*args, "--ticket", assignment_ticket(self.run_id, 1, "write-label", 1))
        return _run_cli(workspace or self.root, *args)

    def test_lesson_index_failure_can_be_traced_without_search_text(self) -> None:
        index = self.root / ".factory/memory/cache/lessons.sqlite3"
        index.parent.mkdir(exist_ok=True, parents=True)
        index.write_bytes(b"unreadable index" * 100)
        result = subprocess.run(
            [
                *CLI,
                "lessons",
                "--workspace",
                str(self.root),
                "search",
                "private-search-canary",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        invocation = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        assert invocation is not None, result.stderr
        page = self.cli("diagnostics", "--invocation", invocation.group(1))
        records = json.loads(page.stdout)["records"]
        self.assertEqual(records[0]["error_code"], "database_corrupt")
        self.assertIn(
            ("database_failed", "lesson_index", "database_corrupt"),
            [(r["event"], r.get("component"), r.get("error_code")) for r in records],
        )
        self.assertNotIn("private-search-canary", page.stdout)
        self.assertNotIn(str(self.root), page.stdout)
        recent = self.cli("diagnostics", "--operation", "lessons.search_lessons", "--limit", "1")
        first = json.loads(recent.stdout)
        self.assertEqual(first["records"], records[:1])
        next_page = self.cli(
            "diagnostics",
            "--operation",
            "lessons.search_lessons",
            "--cursor",
            str(first["next_cursor"]),
        )
        self.assertEqual(json.loads(next_page.stdout)["records"], records[1:])

    def test_search_keeps_result_when_workflow_store_cannot_record_evidence(self) -> None:
        (self.root / ".factory/memory/workflow.sqlite3").write_bytes(b"bad store" * 100)
        result = subprocess.run(
            [
                *CLI,
                "lessons",
                "--workspace",
                str(self.root),
                "search",
                "nothing-matches-this-word",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])
        records = json.loads(
            self.cli("diagnostics", "--operation", "lessons.search_lessons").stdout
        )["records"]
        self.assertEqual(
            [r["event"] for r in records],
            ["operation_completed", "lesson_trace_unavailable", "database_failed"],
        )
        self.assertEqual(records[-1]["component"], "workflow_store")
        self.assertEqual(len({r["invocation_id"] for r in records}), 1)

    def test_nested_invocations_restore_the_outer_workspace(self) -> None:
        other = self.root / "nested"
        other.mkdir()
        with diagnostic_operation(self.root, "context"):
            with diagnostic_operation(other, "project.checks"):
                pass
            event("operation_completed")
        outer = self.cli("diagnostics", "--operation", "context")
        inner = self.cli("diagnostics", "--operation", "project.checks", workspace=other)
        self.assertEqual(len(json.loads(outer.stdout)["records"]), 2)
        self.assertEqual(len(json.loads(inner.stdout)["records"]), 1)
        self.assertEqual(
            json.loads(self.cli("diagnostics", "--operation", "project.checks").stdout)["records"],
            [],
        )

    def test_success_failure_and_secret_exclusion(self) -> None:
        result = self.cli("claim", "write-label")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("diagnostic", result.stdout)
        dispatch = json.loads(result.stdout)["result"]["dispatch"]["dispatch_id"]
        failure = self.cli(
            "retry",
            "write-label",
            "secret-canary",
            "secret-canary",
            "secret-canary",
            "--dispatch",
            dispatch,
        )
        self.assertEqual(failure.returncode, 1)
        invocation = re.search(r"Factory diagnostic invocation: ([a-f0-9]+)", failure.stderr)
        self.assertIsNotNone(invocation)
        assert invocation is not None
        page = self.cli("diagnostics", "--invocation", invocation.group(1))
        self.assertEqual(page.returncode, 0, page.stderr)
        records = json.loads(page.stdout)["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["event"], "operation_failed")
        self.assertEqual(records[0]["run_id"], self.run_id)
        self.assertNotIn("dispatch_id", records[0])
        self.assertEqual(records[0]["level"], "ERROR")
        self.assertNotIn("secret-canary", page.stdout)
        self.assertNotIn("secret-canary", page.stderr)
        by_dispatch = invoke_cli(
            ["workflow", "--workspace", str(self.root), "diagnostics", "--dispatch", dispatch],
            cwd=Path.cwd(),
        )
        self.assertEqual(by_dispatch.returncode, 0, by_dispatch.stderr)
        self.assertEqual(by_dispatch.stderr, "")
        dispatched = json.loads(by_dispatch.stdout)["records"]
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]["event"], "reserved")
        self.assertEqual(dispatched[0]["operation"], "claim")
        self.assertEqual(dispatched[0]["dispatch_id"], dispatch)
        self.assertEqual(dispatched[0]["run_id"], self.run_id)
        self.assertNotIn("secret-canary", by_dispatch.stdout)

    def test_old_journals_are_rejected_without_writes(self) -> None:
        for version in (0, 1):
            with self.subTest(version=version):
                workspace = self.root / f"legacy-{version}"
                path = journal.database_path(workspace)
                path.parent.mkdir(parents=True)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(
                        "CREATE TABLE records (id INTEGER PRIMARY KEY, invocation_id TEXT, run_id TEXT, dispatch_id TEXT, payload TEXT NOT NULL)"
                    )
                    db.execute("INSERT INTO records VALUES (17,'old',NULL,NULL,'{}')")
                    db.execute(f"PRAGMA user_version={version}")
                original = path.read_bytes()
                with self.assertRaises(ValueError):
                    journal.snapshot(workspace)
                with self.assertRaises(OSError):
                    journal.prepare(workspace)
                with self.assertRaises(OSError):
                    journal.append(workspace, "attempt", [], 1)
                with self.assertRaises(OSError):
                    journal.acknowledge(workspace, "test", 1)
                with self.assertRaises(ValueError):
                    journal.delivery_window(workspace, "test")
                self.assertEqual(path.read_bytes(), original)

    def test_real_check_lifecycle_uses_one_execution_and_verification_ticket(self) -> None:
        f = self.fixture
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        node = "verify-label"
        status = self.cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        ticket = json.loads(status.stdout)["result"]["verification_tickets"][node]
        result = self.cli("verify", node, "--ticket", ticket)
        self.assertEqual(result.returncode, 0, result.stderr)
        verification = json.loads(result.stdout)["result"]
        self.assertEqual(verification["outcome"], "PASS")
        execution = verification["receipts"]["behavior"]
        self.assertRegex(execution, r"^[0-9a-f]{64}$")
        page = self.cli("diagnostics", "--dispatch", ticket)
        self.assertEqual(page.returncode, 0, page.stderr)
        records = json.loads(page.stdout)["records"]
        self.assertEqual(
            [r["event"] for r in records],
            [
                "verification_finished",
                "check_finished",
                "check_returned",
                "check_process",
                "check_started",
                "verification_started",
            ],
        )
        self.assertTrue(
            all(r["run_id"] == self.run_id and r["dispatch_id"] == ticket for r in records)
        )
        self.assertEqual([r["execution_id"] for r in records[1:-1]], [execution] * 4)
        self.assertNotIn("execution_id", records[0])
        self.assertNotIn("execution_id", records[-1])
        self.assertEqual(
            [r["operation"] for r in records],
            ["verify", "verify", "_check-worker", "_check-worker", "verify", "verify"],
        )
        self.assertEqual(records[0]["outcome"], "PASS")
        self.assertEqual(records[1]["outcome"], "PASS")
        self.assertNotIn("diagnostics unavailable", result.stderr)
        for candidate in (execution[:32], "x" * 64):
            legacy = dict(records[1], execution_id=candidate)
            self.assertFalse(valid_record(legacy))
            self.assertIsNone(decode_record(json.dumps(legacy)))

    def test_rejections_attribute_only_verified_attempts(self) -> None:
        node = "write-label"
        self.fixture.start(node)
        dispatch = self.fixture.ledger.read()["nodes"][node]["dispatch_id"]
        for supplied, confirmed in ((dispatch, True), ("0" * 32, False)):
            check = self.cli(
                "run", node, "private-check", "--request", "fixture", "--dispatch", supplied
            )
            draft = self.fixture.report(node)
            draft.pop("files")
            draft["dispatch_id"] = supplied
            draft_id = graph_inputs.draft_report(self.root, parse_report_draft(draft))
            report = self.cli("prepare-report", node, draft_id, "private-unknown-receipt")
            for failure, code in (
                (check, "check_resource_missing" if confirmed else "stale_dispatch"),
                (report, "receipt_unavailable" if confirmed else "stale_report"),
            ):
                self.assertEqual(failure.returncode, 1, failure.stdout)
                match = re.search(r"invocation: ([a-f0-9]+)", failure.stderr)
                assert match is not None, failure.stderr
                before = journal.snapshot(self.root)
                page = invoke_cli(
                    [
                        "workflow",
                        "--workspace",
                        str(self.root),
                        "diagnostics",
                        "--invocation",
                        match.group(1),
                    ],
                    cwd=Path.cwd(),
                )
                self.assertEqual(0, page.returncode, page.stderr)
                self.assertEqual("", page.stderr)
                self.assertEqual(before, journal.snapshot(self.root))
                (record,) = json.loads(page.stdout)["records"]
                self.assertEqual(record["error_code"], code)
                self.assertEqual(record.get("dispatch_id"), dispatch if confirmed else None)
                self.assertEqual((record["node_id"], record["run_id"]), (node, self.run_id))
                self.assertNotIn("private", page.stdout)

    def test_late_result_acknowledges_only_the_original_dispatch(self) -> None:
        node = "write-label"
        f = self.fixture
        f.start(node)
        first = f.ledger.read()["nodes"][node]["dispatch_id"]
        f.ledger.finish(node, f.report(node))
        f.ledger.retry(node, "tests", "Retry", "Prior work ended")
        f.start(node)
        current = f.ledger.read()["nodes"][node].copy()
        for bad_node, bad_dispatch in (("verify-label", first), (node, current["dispatch_id"])):
            self.assertNotEqual(self.cli("ack-result", bad_node, bad_dispatch).returncode, 0)
        for _ in range(2):
            self.assertEqual(self.cli("ack-result", node, first).returncode, 0)
        state = f.ledger.read()
        self.assertEqual(state["processed_results"], [first])
        self.assertEqual(state["nodes"][node], current)
        events = [e for e in state["events"] if e["event"] == "result_acknowledged"]
        self.assertEqual([e.get("dispatch_id") for e in events], [first])
        page = self.cli("diagnostics", "--operation", "ack-result")
        records = json.loads(page.stdout)["records"]
        self.assertEqual(
            [r.get("dispatch_id") for r in records if r["event"] == "result_acknowledged"], [first]
        )

    def test_pause_and_resume_are_recorded(self) -> None:
        pause = self.cli("pause", "user request")
        paused_state = self.fixture.ledger.read()
        resume = self.cli("resume")
        resumed_state = self.fixture.ledger.read()
        page = self.cli("diagnostics", "--run", self.run_id)
        self.assertEqual(pause.returncode, 0, pause.stderr)
        self.assertEqual(resume.returncode, 0, resume.stderr)
        for action, result in (("pause", pause), ("resume", resume)):
            with self.subTest(action=action):
                self.assertEqual(result.stderr, "")
        self.assertTrue(json.loads(pause.stdout)["ok"])
        self.assertTrue(json.loads(resume.stdout)["ok"])
        self.assertEqual(paused_state["pause_reason"], "user request")
        self.assertNotIn("pause_reason", resumed_state)
        self.assertEqual(page.returncode, 0, page.stderr)
        records = json.loads(page.stdout)["records"]
        self.assertEqual(
            [(record["operation"], record["event"]) for record in records],
            [("resume", "resumed"), ("pause", "paused")],
        )

    def test_pause_and_resume_report_unavailable_journal(self) -> None:
        (self.root / ".factory/diagnostics").write_text("unavailable")
        for action in (("pause", "user request"), ("resume",)):
            with self.subTest(action=action[0]):
                result = self.cli(*action)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["ok"])
                self.assertIn("Factory diagnostics unavailable", result.stderr)
                state = self.fixture.ledger.read()
                expected = "user request" if action[0] == "pause" else None
                self.assertEqual(state.get("pause_reason"), expected)

    def test_acp_rejection_is_retrievable(self) -> None:
        result = subprocess.run(
            [*CLI, "acpx", "--workspace", str(self.root), "prepare", "missing"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        self.assertIsNotNone(match)
        assert match is not None
        page = self.cli("diagnostics", "--invocation", match.group(1))
        record = json.loads(page.stdout)["records"][0]
        self.assertEqual(record["operation"], "acp_prepare")
        self.assertEqual(record["run_id"], self.run_id)

    def test_retry_keeps_prior_dispatch_in_journal(self) -> None:
        self.fixture.start("write-label")
        dispatch = self.fixture.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        self.fixture.ledger.unknown("write-label", "fixture interrupted")
        self.fixture.ledger.resolve("write-label", "blocked", "fixture stopped")
        result = self.cli(
            "retry", "write-label", "recovery", "retry", "terminal", "--dispatch", dispatch
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        page = self.cli("diagnostics", "--dispatch", dispatch)
        records = json.loads(page.stdout)["records"]
        self.assertEqual([record["event"] for record in records], ["retry"])

    def test_bind_rejection_identifies_selected_dispatch(self) -> None:
        claim = self.cli("claim", "write-label")
        dispatch = json.loads(claim.stdout)["result"]["dispatch"]["dispatch_id"]
        failure = self.cli(
            "bind", "write-label", "fixture-handle", "wrong-model", "--dispatch", dispatch
        )
        self.assertEqual(failure.returncode, 1, failure.stdout)
        match = re.search(r"invocation: ([a-f0-9]+)", failure.stderr)
        assert match is not None
        page = self.cli("diagnostics", "--invocation", match.group(1))
        record = json.loads(page.stdout)["records"][0]
        self.assertEqual(record["dispatch_id"], dispatch)

    def test_failed_init_does_not_claim_existing_run(self) -> None:
        result = self.cli("init", "missing-graph.json")
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        assert match is not None
        page = self.cli("diagnostics", "--invocation", match.group(1))
        record = json.loads(page.stdout)["records"][0]
        self.assertNotIn("run_id", record)
        self.assertNotIn("dispatch_id", record)

    def test_acp_doctor_failure_has_reference(self) -> None:
        config = self.fixture.config_file(
            lambda raw: raw["acpx"].update(command="/not-a-real-acpx-executable")
        )
        result = subprocess.run(
            [
                *CLI,
                "acpx",
                "--workspace",
                str(self.root),
                "--config",
                str(config),
                "doctor",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        self.assertIsNotNone(match)
        assert match is not None
        page = self.cli("diagnostics", "--invocation", match.group(1))
        record = json.loads(page.stdout)["records"][0]
        self.assertEqual(record["error_code"], "executable_unavailable")
        self.assertEqual(record["level"], "ERROR")

    def test_parallel_calls(self) -> None:
        barrier = threading.Barrier(4, timeout=10)

        def claim(_: int) -> subprocess.CompletedProcess[str]:
            barrier.wait()
            return self.cli("claim", "missing")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            failures = list(pool.map(claim, range(4)))
        ids = [re.search(r"invocation: ([a-f0-9]+)", r.stderr) for r in failures]
        self.assertTrue(all(r.returncode == 1 for r in failures))
        for result, match in zip(failures, ids, strict=True):
            self.assertTrue(match is not None or "diagnostics unavailable" in result.stderr)
        logged_ids = {match.group(1) for match in ids if match}
        self.assertEqual(len(logged_ids), sum(bool(match) for match in ids))
        self.assertTrue(logged_ids)
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            payloads = [json.loads(row[0]) for row in db.execute("SELECT payload FROM records")]
        self.assertTrue(logged_ids <= {row["invocation_id"] for row in payloads})

    def test_page_bound(self) -> None:
        seed = self.cli("claim", "missing")
        self.assertEqual(1, seed.returncode, seed.stderr)
        match = re.search(r"invocation: ([a-f0-9]+)", seed.stderr)
        self.assertIsNotNone(match, seed.stderr)
        assert match is not None
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            row = db.execute(
                "SELECT payload FROM records WHERE invocation_id = ? AND run_id = ? ORDER BY id LIMIT 1",
                (match.group(1), self.run_id),
            ).fetchone()
        self.assertIsNotNone(row)
        assert row is not None
        payload = json.loads(row[0])
        rows = []
        for i in range(40):
            payload["node_id"] = f"page-node-{i}"
            rows.append(LogRow(json.dumps(payload), self.run_id, None))
        journal.append(self.root, payload["invocation_id"], rows, 1)
        page = self.cli("diagnostics", "--run", self.run_id)
        self.assertEqual(0, page.returncode, page.stderr)
        self.assertLessEqual(len(page.stdout.encode()), 8192)
        result = json.loads(page.stdout)
        self.assertEqual(len(result["records"]), 30)
        self.assertGreater(result["next_cursor"], 0)
        second = self.cli(
            "diagnostics", "--run", self.run_id, "--cursor", str(result["next_cursor"])
        )
        self.assertEqual(0, second.returncode, second.stderr)
        second_records = json.loads(second.stdout)["records"]
        self.assertGreaterEqual(len(second_records), 10)
        self.assertEqual(
            [f"page-node-{i}" for i in range(39, 9, -1)],
            [r["node_id"] for r in result["records"]],
        )
        self.assertEqual(
            [f"page-node-{i}" for i in range(9, -1, -1)],
            [r["node_id"] for r in second_records[:10]],
        )

    def test_unavailable_does_not_change_outcome(self) -> None:
        (self.root / ".factory/diagnostics").write_text("unavailable")
        success = self.cli("claim", "write-label")
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertTrue(json.loads(success.stdout)["ok"])
        self.assertIn("diagnostics unavailable", success.stderr)
        failure = self.cli("claim", "missing")
        self.assertEqual(failure.returncode, 1)
        self.assertIn("BLOCKED:", failure.stderr)
        self.assertIn("diagnostics unavailable", failure.stderr)

    def test_busy_journal_flushes_after_workflow_unlock(self) -> None:
        self.cli("claim", "missing")
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        from factory.runtime.workflow import Ledger

        ledger = Ledger(self.root)
        lock_path = self.root / ".factory/memory/state/workflow.lock"
        code = "\n".join(
            [
                "import sys",
                "sys.path.insert(0, sys.argv[1])",
                "from factory.runtime import workflow_cli",
                "original = workflow_cli.initialize",
                "def initialize(workspace, operation, *, store):",
                "    handler = original(workspace, operation, store=store)",
                "    print('READY', flush=True)",
                "    sys.stdin.readline()",
                "    return handler",
                "workflow_cli.initialize = initialize",
                "sys.argv = ['workflow.py', '--workspace', sys.argv[2], 'claim', 'write-label', '--ticket', sys.argv[3]]",
                "workflow_cli.main()",
            ]
        )
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                str(TOOLING_ROOT),
                str(self.root),
                assignment_ticket(self.run_id, 1, "write-label", 1),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            assert process.stdout is not None and process.stdin is not None
            self.assertEqual(process.stdout.readline().strip(), "READY")
            with closing(sqlite3.connect(path)) as db:
                db.execute("BEGIN IMMEDIATE")
                process.stdin.write("go\n")
                process.stdin.flush()
                deadline = time.monotonic() + 0.8
                unlocked = False
                while time.monotonic() < deadline:
                    state = ledger.read()
                    if state["nodes"]["write-label"]["status"] == "reserved":
                        try:
                            with command_worker.lock(lock_path):
                                unlocked = True
                                break
                        except Invalid:
                            pass
                    time.sleep(0.005)
                db.rollback()
                self.assertTrue(unlocked, "workflow lock held by diagnostic contention")
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertTrue(json.loads(stdout)["ok"])
            self.assertNotIn("diagnostics unavailable", stderr)
        records = json.loads(self.cli("diagnostics", "--run", self.run_id).stdout)["records"]
        self.assertIn("reserved", [record["event"] for record in records])

    def test_otlp_snapshot_reads_validated_logs_and_links_the_existing_attempt(self) -> None:
        def telemetry(*args: str) -> str:
            return subprocess.check_output(
                [*CLI, "telemetry", "--workspace", str(self.root), *args],
                text=True,
                env={**os.environ, "OTEL_SDK_DISABLED": "true"},
            )

        self.assertEqual(telemetry("journal"), "")
        self.assertEqual(json.loads(telemetry("journal", "--json")), [])
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        self.assertFalse(path.exists())
        self.assertEqual(self.cli("claim", "write-label").returncode, 0)
        self.assertEqual(self.cli("claim", "missing").returncode, 1)
        with closing(sqlite3.connect(path)) as db, db:
            records = [
                json.loads(raw) for (raw,) in db.execute("SELECT payload FROM records ORDER BY id")
            ]
            db.execute(
                "INSERT INTO records (payload) VALUES (?)",
                (json.dumps({**records[0], "prompt": "private-canary"}),),
            )
        output = telemetry("journal")
        self.assertNotIn("private-canary", output)
        self.assertEqual(output, telemetry("journal"))
        self.assertEqual(
            json.loads(telemetry("journal", "--json")),
            [json.loads(line) for line in output.splitlines()],
        )
        logs = [
            json.loads(line)["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
            for line in output.splitlines()
        ]
        self.assertEqual([log["eventName"] for log in logs], [r["event"] for r in records])
        timeline = json.loads(telemetry("show", "--run", self.run_id))["observations"]
        attempt = next(item for item in timeline if item["name"] == "factory.attempt")
        claim = next(log for log in logs if log["eventName"] == "reserved")
        self.assertEqual(
            (claim["traceId"], claim["spanId"]), (attempt["trace_id"], attempt["span_id"])
        )
        self.assertEqual(claim["severityNumber"], 9)
        self.assertEqual(logs[-1]["severityNumber"], 17)
        self.assertTrue(int(claim["timeUnixNano"]) > 0)

    def test_telemetry_json_errors_for_corrupt_local_databases(self) -> None:
        journal_path = journal.database_path(self.root)
        journal_path.parent.mkdir(exist_ok=True, parents=True)
        journal_path.write_bytes(b"unreadable diagnostics")
        (self.root / workflow_db.DATABASE).write_bytes(b"unreadable observations")
        for command, code in (
            (["journal"], "journal_unavailable"),
            (["show", "--run", self.run_id], "observations_unavailable"),
        ):
            with self.subTest(command=command):
                result = subprocess.run(
                    [*CLI, "telemetry", "--workspace", str(self.root), *command, "--json"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
                response = json.loads(result.stdout)
                self.assertFalse(response["ok"])
                self.assertEqual(response["error"]["code"], code)

    def test_retention_and_interrupted_transaction(self) -> None:
        self.cli("claim", "missing")
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                "INSERT INTO records (invocation_id, payload) VALUES (?, ?)",
                [("old", "{}") for _ in range(5_001)],
            )
        code = (
            "import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
            "c.execute('BEGIN IMMEDIATE'); "
            "c.execute(\"INSERT INTO records (invocation_id,payload) VALUES ('dead','{}')\"); "
            "os._exit(17)"
        )
        child = subprocess.run([sys.executable, "-c", code, str(path)], check=False)
        self.assertEqual(child.returncode, 17)
        failure = self.cli("claim", "missing")
        self.assertEqual(failure.returncode, 1)
        self.assertNotIn("diagnostics unavailable", failure.stderr)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM records").fetchone()[0], 5_000)
            self.assertEqual(
                db.execute("SELECT count(*) FROM records WHERE invocation_id='dead'").fetchone()[0],
                0,
            )

    def test_cursor_survives_retention_between_pages(self) -> None:
        self.cli("claim", "missing")
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            payload = json.loads(db.execute("SELECT payload FROM records").fetchone()[0])
            db.execute("DELETE FROM records")
            for i in range(5_000):
                payload["node_id"] = f"node-{i}"
                db.execute(
                    "INSERT INTO records (run_id, payload) VALUES (?, ?)",
                    (self.run_id, json.dumps(payload)),
                )
        first = json.loads(self.cli("diagnostics", "--run", self.run_id).stdout)
        self.assertEqual(first["records"][-1]["node_id"], "node-4970")
        payload["node_id"] = "new-node"
        journal.append(
            self.root,
            payload["invocation_id"],
            [LogRow(json.dumps(payload), self.run_id, None)] * 20,
            1,
        )
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM records").fetchone()[0], 5_000)
            oldest = json.loads(
                db.execute("SELECT payload FROM records ORDER BY id LIMIT 1").fetchone()[0]
            )
        self.assertEqual(oldest["node_id"], "node-20")
        second = json.loads(
            self.cli(
                "diagnostics", "--run", self.run_id, "--cursor", str(first["next_cursor"])
            ).stdout
        )
        self.assertEqual(second["records"][0]["node_id"], "node-4969")

    def test_untrusted_read_fields_are_rejected(self) -> None:
        result = self.cli("claim", "missing")
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        assert match is not None
        invocation_id = match.group(1)
        before = self.cli("diagnostics", "--invocation", invocation_id)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertNotIn("secret-canary", before.stdout + before.stderr)
        (original,) = json.loads(before.stdout)["records"]
        self.assertEqual(original["invocation_id"], invocation_id)
        self.assertTrue(valid_record(original))
        self.assertEqual(decode_record(json.dumps(original)), original)
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            rows = db.execute(
                "SELECT id, payload FROM records WHERE invocation_id = ?", (invocation_id,)
            ).fetchall()
            self.assertEqual(len(rows), 1)
            record_id, raw = rows[0]
            payload = json.loads(raw)
            self.assertEqual(payload, original)
            payload["prompt"] = "secret-canary"
            with self.assertRaises(ValidationError) as rejected:
                JOURNAL_RECORD.validate_python(payload)
            self.assertTrue(
                any(
                    error["loc"] == ("prompt",) and error["type"] == "extra_forbidden"
                    for error in rejected.exception.errors()
                )
            )
            self.assertFalse(valid_record(payload))
            self.assertIsNone(decode_record(json.dumps(payload)))
            updated = db.execute(
                "UPDATE records SET payload = ? WHERE id = ? AND invocation_id = ?",
                (json.dumps(payload), record_id, invocation_id),
            )
            self.assertEqual(updated.rowcount, 1)
        page = self.cli("diagnostics", "--invocation", invocation_id)
        self.assertEqual(page.returncode, 0, page.stderr)
        self.assertEqual(json.loads(page.stdout)["records"], [])
        self.assertNotIn("secret-canary", page.stdout + page.stderr)

    def test_hardlink_diagnostics_does_not_touch_target(self) -> None:
        source = self.root / "external.sqlite3"
        source.write_bytes(b"untouched")
        directory = self.root / ".factory/diagnostics"
        directory.mkdir(parents=True)
        try:
            os.link(source, directory / "journal.sqlite3")
        except OSError:
            self.skipTest("hardlinks unavailable")
        result = self.cli("claim", "missing")
        self.assertEqual(result.returncode, 1)
        self.assertIn("diagnostics unavailable", result.stderr)
        self.assertEqual(source.read_bytes(), b"untouched")

    def test_hardlinked_sidecar_does_not_touch_target(self) -> None:
        self.cli("claim", "missing")
        source = self.root / "external-sidecar"
        source.write_bytes(b"untouched")
        sidecar = self.root / ".factory/diagnostics/journal.sqlite3-wal"
        try:
            os.link(source, sidecar)
        except OSError:
            self.skipTest("hardlinks unavailable")
        result = self.cli("claim", "missing")
        self.assertEqual(result.returncode, 1)
        self.assertIn("diagnostics unavailable", result.stderr)
        self.assertEqual(source.read_bytes(), b"untouched")

    def test_control_field_canary_is_rejected(self) -> None:
        result = self.cli("claim", "missing")
        match = re.search(r"invocation: ([a-f0-9]+)", result.stderr)
        assert match is not None
        invocation_id = match.group(1)
        before = self.cli("diagnostics", "--invocation", invocation_id)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertNotIn("SECRET_CANARY", before.stdout + before.stderr)
        (original,) = json.loads(before.stdout)["records"]
        self.assertEqual(original["invocation_id"], invocation_id)
        self.assertTrue(valid_record(original))
        self.assertEqual(decode_record(json.dumps(original)), original)
        path = self.root / ".factory/diagnostics/journal.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            rows = db.execute(
                "SELECT id, payload FROM records WHERE invocation_id = ?", (invocation_id,)
            ).fetchall()
            self.assertEqual(len(rows), 1)
            record_id, raw = rows[0]
            payload = json.loads(raw)
            self.assertEqual(payload, original)
            payload["event"] = "SECRET_CANARY"
            JOURNAL_RECORD.validate_python(payload)
            self.assertIn(original["event"], EVENTS)
            self.assertNotIn(payload["event"], EVENTS)
            self.assertFalse(valid_record(payload))
            self.assertIsNone(decode_record(json.dumps(payload)))
            updated = db.execute(
                "UPDATE records SET payload = ? WHERE id = ? AND invocation_id = ?",
                (json.dumps(payload), record_id, invocation_id),
            )
            self.assertEqual(updated.rowcount, 1)
        page = self.cli("diagnostics", "--invocation", invocation_id)
        self.assertEqual(page.returncode, 0, page.stderr)
        self.assertEqual(json.loads(page.stdout)["records"], [])
        self.assertNotIn("SECRET_CANARY", page.stdout + page.stderr)

    def test_symlink_diagnostics_does_not_touch_target(self) -> None:
        target = self.root / "outside"
        target.mkdir()
        marker = target / "journal.sqlite3"
        marker.write_text("untouched")
        try:
            (self.root / ".factory/diagnostics").symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        result = self.cli("claim", "missing")
        self.assertEqual(result.returncode, 1)
        self.assertIn("diagnostics unavailable", result.stderr)
        self.assertEqual(marker.read_text(), "untouched")


if __name__ == "__main__":
    unittest.main()
