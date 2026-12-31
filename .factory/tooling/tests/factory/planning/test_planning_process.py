"""Planning recovers from exact saved input and publishes only its reviewed revision."""

import json
import sqlite3
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.database.provider import current_database
from factory.database.sqlite import graph_documents, workflow_db
from factory.graphs.definition import load
from factory.processes import cli, engine, publication
from factory.processes.records import Attempt, Process, ProcessRun, ProcessState
from factory.runtime import graph_inputs
from factory.runtime.workflow_core import Invalid, digest
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.planning.fixture_plan import PLAN
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("process", "statuses", "expected"),
    [
        ("planning", ["done"] * 3, "spawn"),
        ("planning", ["failed", "done", "failed"], "spawn"),
        ("planning", ["failed", "failed", "done", "failed"], "exhausted"),
        ("planning", ["failed", "failed", "reserved"], "reconcile"),
        ("planning", ["failed", "failed", "running"], "reconcile"),
        ("planning", ["failed", "failed", "unknown"], "reconcile"),
        ("decompose", ["done"] * 3, "exhausted"),
    ],
)
def test_claim_keeps_technical_budget_separate_from_planning_turns(
    process: Process, statuses: list[str], expected: str
) -> None:
    attempts = [
        Attempt.model_validate(
            {
                "node": "author",
                "role": "worker",
                "dispatch": f"ticket-{n}",
                "number": n,
                "status": status,
            }
        )
        for n, status in enumerate(statuses, 1)
    ]
    run = ProcessRun(
        run_id="test-run",
        process=process,
        subject={},
        definitions={},
        handlers={},
        state=ProcessState(phase="intake", attempts={"author": attempts}),
        revision=0,
    )
    offer = engine.Offer("author", "worker")
    stored = run.state.attempts["author"]
    if expected == "exhausted":
        with pytest.raises(ValueError, match="Assignment attempt budget exhausted"):
            engine.claim(run, offer)
        assert stored == attempts
        return
    receipt = engine.claim(run, offer)
    assert receipt["action"] == expected
    if expected == "reconcile":
        assert receipt["dispatch"] == attempts[-1].dispatch
        assert stored == attempts
    else:
        assert receipt["number"] == len(statuses) + 1
        assert stored[:-1] == attempts


class PlanningProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = WorkflowFixture(self.addCleanup)
        self.config = self.f.config_file(lambda c: c["execution"].update(workspace="shared"))
        self.root = self.f.root
        self.draft = self.root / "draft.md"
        self.draft.write_text(PLAN)
        self.approved = self.root / "approved.md"
        self.approved.write_text(
            PLAN.replace("status: draft", "status: approved", 1).replace(
                "approved_revision: none", "approved_revision: 1", 1
            )
        )
        self.run_id = ""
        self.count = 0
        self.in_process = False

    def call(
        self,
        action: str,
        *items: str,
        ok: bool = True,
        request: str | None = None,
        fresh_process: bool = False,
    ) -> Any:
        self.count += 1
        args = [
            "--workspace",
            str(self.root),
            "--config",
            str(self.config),
            "--request",
            request or f"r{self.count}",
        ]
        if self.run_id:
            args.extend(("--run", self.run_id))
        cmd = ["planning", "run", action, *args, *items]
        if self.in_process and not fresh_process:
            result = invoke_cli(cmd, cwd=Path.cwd())
        else:
            result = subprocess.run([*CLI, *cmd], capture_output=True, text=True)
        self.assertEqual(0 if ok else 1, result.returncode, (result.stdout, result.stderr))
        self.assertEqual("", result.stderr)
        payload = json.loads(result.stdout)
        if not ok:
            self.assertEqual("planning_run", payload["error"]["code"])
        return payload

    @pytest.mark.level("integration")
    def test_material_gap_holds_before_work_and_explicit_no_plan_overrides_delegation(self) -> None:
        source = self.f.g["sources"]["request"]
        source["semantic_gap"] = "Which host may use the trust override?"
        cmd = [*CLI, "workflow", "--workspace", str(self.root), "--config", str(self.config)]
        for refs, code in [
            ({}, "NEEDS_PLANNING"),
            ({"delegated_planning_ref": "owner delegates policy choice"}, "PLANNING_REQUIRED"),
            ({"no_plan_ref": "owner later forbids planning"}, "NEEDS_PLANNING"),
        ]:
            source.update(refs)
            proposal = graph_inputs.propose(self.root, self.f.g)
            result = subprocess.run([*cmd, "init", proposal], capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn(code, result.stderr + result.stdout)
            self.assertEqual("before", (self.root / "lib/example.dart").read_text())
            self.assertFalse(self.f.ledger.runs.has_current(self.root))

    @pytest.mark.level("integration")
    def test_list_and_status_explain_stale_planning_without_resuming(self) -> None:
        self.in_process = True
        self.intake()
        self.call("claim")
        self.call("pause", "--evidence", "Wait for the owner")
        run_id, self.run_id = self.run_id, ""
        repository = current_database().processes
        before = repository.get(self.root, run_id)
        history = repository.history(self.root, run_id)
        with patch.object(engine, "handlers", return_value={"changed.py": "new"}):
            listed = self.call("list")
            assert listed["project"] == str(self.root) and listed["process"] == "planning"
            assert [item["run_id"] for item in listed["runs"]] == [run_id]
            self.run_id = run_id
            seen = self.call("status")
            assert seen["revision"] == before.revision
            assert seen["last_evidence"] == {"event": "pause", "revision": before.revision}
            assert seen["action"] == "restore_handlers" and not seen["handlers_match"]
            assert seen["command"] == ["planning", "run", "status", "--run", run_id]
            assert seen["outstanding_work"][0]["status"] == "reserved"
            result = self.call("resume", ok=False)
            assert "Registered process handlers changed" in result["error"]["message"]
        assert repository.history(self.root, run_id) == history
        assert repository.get(self.root, run_id) == before

    @pytest.mark.level("integration")
    def test_claim_checks_the_actual_context_handler_before_reserving(self) -> None:
        self.in_process = True
        package = self.config.parent / "tooling/factory"
        with patch.object(engine, "PACKAGE", package):
            self.intake()
            history = current_database().processes.history(self.root, self.run_id)
            context = package / "context/context.py"
            original = context.read_bytes()
            context.write_bytes(original + b"\n# changed context handler\n")
            status = self.call("status")
            self.assertEqual("restore_handlers", status["action"])
            self.assertFalse(status["handlers_match"])
            error = self.call("claim", ok=False, request="same")["error"]["message"]
            self.assertIn("handlers changed", error)
            self.assertEqual(history, current_database().processes.history(self.root, self.run_id))
            context.write_bytes(original)
            (package / "notes.md").write_text("Not an executable module.")
            self.assertEqual("spawn", self.call("claim", request="same")["action"])

    def intake(self, *extra: str) -> None:
        self.run_id = self.call(
            "init",
            "--task",
            "Design a bounded playback change",
            "--destination",
            "plans/result.md",
            *extra,
        )["run_id"]

    def start(self, *extra: str) -> str:
        self.intake(*extra)
        ticket = self.call("claim", request="claim-architect")["dispatch"]
        replay = self.call("claim", request="claim-architect", fresh_process=True)
        self.assertEqual(ticket, replay["dispatch"])
        self.assertEqual("reconcile", self.call("claim")["action"])
        self.call("bind", "--dispatch", ticket, "--handle", "architect-one")
        return str(ticket)

    def request_revision(self, ticket: str, turn: int) -> tuple[str, ...]:
        self.draft.write_text(PLAN.replace("revision: 1", f"revision: {turn}", 1))
        self.call("bind", "--dispatch", ticket, "--handle", f"architect-{turn}")
        report = self.call(
            "report",
            "--dispatch",
            ticket,
            "--outcome",
            "PLAN_READY",
            "--evidence",
            f"Candidate for owner turn {turn}",
            "--file",
            str(self.draft),
        )
        return (
            "--basis",
            report["candidate"],
            "--actor",
            "independent-coordinator",
            "--outcome",
            "NEEDS_WORK",
            "--evidence",
            f"Owner requests another revision after turn {turn}",
        )

    @pytest.mark.level("integration")
    def test_four_requested_turns_and_replayed_review(self) -> None:
        self.in_process = True
        self.intake()
        bases: set[str] = set()
        for turn in range(1, 5):
            claim = self.call("claim")
            self.assertEqual(("spawn", turn), (claim["action"], claim["number"]))
            args = self.request_revision(claim["dispatch"], turn)
            bases.add(args[1])
            key = f"review-{turn}"
            verdict = self.call("review", *args, request=key)
            self.assertEqual("needs_work", verdict["verdict"])
            if turn == 1:
                revision = self.call("status")["revision"]
                self.assertEqual(
                    verdict, self.call("review", *args, request=key, fresh_process=True)
                )
                self.assertEqual(revision, self.call("status")["revision"])
        history = self.call("history")
        self.assertEqual(4, len(bases))
        self.assertEqual(["done"] * 4, [a["status"] for a in history["attempts"]["architect"]])
        self.assertEqual(4, sum(event["event"] == "review" for event in history["events"]))
        self.assertFalse((self.root / "plans/result.md").exists())

    @pytest.mark.level("integration")
    def test_lost_ticket_replays_without_spawn_and_stopped_failures_survive_revision(self) -> None:
        self.in_process = True
        self.intake()
        original = self.call("claim", request="original-claim")
        ticket = original["dispatch"]
        reserved = self.call("claim")
        self.assertEqual(
            ("reconcile", ticket, "reserved"),
            (reserved["action"], reserved["dispatch"], reserved["status"]),
        )
        self.call("lost", "--dispatch", ticket, "--evidence", "Dispatch response lost")
        recovered = self.call("claim", fresh_process=True)
        self.assertEqual(
            ("reconcile", ticket, "unknown"),
            (recovered["action"], recovered["dispatch"], recovered["status"]),
        )
        replay = self.call("claim", request="original-claim", fresh_process=True)
        self.assertEqual(
            ("reconcile", ticket, "unknown"),
            (replay["action"], replay["dispatch"], replay["status"]),
        )
        self.assertEqual(original, replay["receipt"])
        self.call("cancel", "--evidence", "Cannot cancel while outcome is unknown", ok=False)
        for number in (1, 2):
            if number == 2:
                claim = self.call("claim")
                self.assertEqual(("spawn", number), (claim["action"], claim["number"]))
                ticket = claim["dispatch"]
            stopped = self.call(
                "stopped",
                "--dispatch",
                ticket,
                "--evidence",
                "Transport confirmed worker stopped without result",
                request=f"stopped-{number}",
            )
            self.assertEqual("failed", stopped["status"])
            self.assertEqual(
                stopped,
                self.call(
                    "stopped",
                    "--dispatch",
                    ticket,
                    "--evidence",
                    "Transport confirmed worker stopped without result",
                    request=f"stopped-{number}",
                    fresh_process=True,
                ),
            )
        useful = self.call("claim")
        self.assertEqual(("spawn", 3), (useful["action"], useful["number"]))
        self.call("review", *self.request_revision(useful["dispatch"], 1))
        next_turn = self.call("claim", fresh_process=True)
        self.assertEqual(("spawn", 4), (next_turn["action"], next_turn["number"]))
        self.call("stopped", "--dispatch", next_turn["dispatch"], "--evidence", "Confirmed stop")
        blocked = self.call("claim", ok=False, fresh_process=True)
        self.assertEqual("Assignment attempt budget exhausted", blocked["error"]["message"])
        attempts = self.call("history")["attempts"]["architect"]
        self.assertEqual([1, 2, 3, 4], [a["number"] for a in attempts])
        self.assertEqual(["failed", "failed", "done", "failed"], [a["status"] for a in attempts])
        self.assertEqual(4, len({a["dispatch"] for a in attempts}))

    def approved_candidate(self, ticket: str) -> None:
        destination = self.root / "plans/result.md"
        original = publication.identity(destination)
        sketch = self.root / "sketch.yaml"
        sketch.write_text("boundary: []\nverify: [boundary]\n")
        output = self.call(
            "report",
            "--dispatch",
            ticket,
            "--outcome",
            "PLAN_READY",
            "--evidence",
            "Closure of all material decisions",
            "--file",
            str(self.draft),
            "--sketch",
            str(sketch),
        )
        status = self.call("status")
        self.assertEqual("review", status["action"])
        self.assertEqual(["boundary"], status["candidate"]["sketch"]["verify"])
        args = (
            "--basis",
            output["candidate"],
            "--outcome",
            "APPROVED",
            "--file",
            str(self.approved),
            "--reference",
            "owner-message-12",
            "--evidence",
            "Scope and three plan gates checked",
        )
        rejected = self.call("review", *args, "--actor", "architect-one", ok=False)
        self.assertIn("Independent reviewer", rejected["error"]["message"])
        self.call("review", *args, "--actor", "independent-coordinator")
        self.assertEqual(original, publication.identity(destination))

    @pytest.mark.level("integration")
    def test_approved_publication_handles_lost_commit_and_preserves_history(self) -> None:
        self.in_process = True
        ticket = self.start(
            "--continuation",
            "implement",
            "--authorization",
            "owner requested implementation after approval",
        )
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        # Simulate the process dying after rename and just before the SQLite write.
        args = cli.build_parser().parse_args(
            [
                "publish",
                "--workspace",
                str(self.root),
                "--config",
                str(self.config),
                "--run",
                self.run_id,
                "--request",
                "install",
            ]
        )
        with (
            patch.object(
                current_database().processes, "save", side_effect=RuntimeError("interrupted commit")
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted commit"),
        ):
            cli.operate(args, "planning")
        target = self.root / "plans/result.md"
        self.assertEqual(self.approved.read_bytes(), target.read_bytes())
        first = self.call("publish", request="install", fresh_process=True)
        self.assertEqual(first, self.call("publish", request="install", fresh_process=True))
        self.assertEqual(self.approved.read_bytes(), target.read_bytes())
        self.assertEqual("implement", first["continuation"])
        proposal = graph_inputs.propose_plan(self.root, self.f.g, "request", first["destination"])
        cmd = [*CLI, "workflow", "--workspace", str(self.root), "--config", str(self.config)]
        result = subprocess.run([*cmd, "init", proposal, "--json"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn(
            "write-label",
            json.loads(subprocess.check_output([*cmd, "status", "--json"]))["result"]["runnable"],
        )

        self.call("clean")
        history = self.call("history", fresh_process=True)
        self.assertEqual(1, len([e for e in history["events"] if e["event"] == "publish"]))
        self.assertEqual(
            digest(self.approved.read_bytes()), history["facts"]["approved"]["content_hash"]
        )
        self.assertEqual(ticket, history["attempts"]["architect"][0]["dispatch"])

    def transfer_intake(self) -> tuple[str, int, tuple[str, ...]]:
        ticket = self.start()
        source = self.run_id
        self.call(
            "report",
            "--dispatch",
            ticket,
            "--outcome",
            "PLAN_READY",
            "--evidence",
            "Source draft is ready for a new session",
            "--file",
            str(self.draft),
        )
        status = self.call("status")
        return (
            source,
            status["revision"],
            (
                "--predecessor",
                source,
                "--predecessor-revision",
                str(status["candidate"]["revision"]),
                "--predecessor-draft",
                status["candidate"]["sha256"],
                "--authorization",
                "owner-transfer-41",
            ),
        )

    @pytest.mark.level("integration")
    def test_transfer_requires_the_cited_owner_acknowledgement(self) -> None:
        self.in_process = True
        source, source_revision, continuation = self.transfer_intake()
        ticket = self.start(*continuation)
        successor = self.run_id
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        for args in ((), ("--reference", "another-owner-decision")):
            failure = self.call("publish", *args, ok=False)
            self.assertIn("owner acknowledgement", failure["error"]["message"])
        self.assertFalse((self.root / "plans/result.md").exists())
        self.run_id = source
        self.assertEqual(source_revision, self.call("status")["revision"])
        self.run_id = successor
        self.assertEqual("publish", self.call("status")["action"])

    @pytest.mark.level("integration")
    def test_transfer_rolls_back_both_rows_and_reconciles_once_with_two_writers(self) -> None:
        self.in_process = True
        source, source_revision, continuation = self.transfer_intake()
        self.intake()
        independent = self.run_id
        independent_before = self.call("history")
        ticket = self.start(*continuation)
        successor = self.run_id
        self.approved_candidate(ticket)
        prepared = self.call("prepare-publication")
        ticket = self.start(*continuation)
        competing = self.run_id
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        competing_before = self.call("history")

        def publish_args(run_id: str, request: str) -> list[str]:
            return [
                "publish",
                "--workspace",
                str(self.root),
                "--config",
                str(self.config),
                "--run",
                run_id,
                "--request",
                request,
                "--reference",
                "owner-transfer-41",
            ]

        real_write = graph_documents.write

        def interrupt_source_write(db: sqlite3.Connection, kind: str, value: object) -> str:
            if (
                kind == "process-state"
                and isinstance(value, dict)
                and value.get("terminal") == "transferred"
            ):
                self.assertEqual(
                    (1,),
                    db.execute(
                        "SELECT closed FROM process_runs WHERE run_id=?", (successor,)
                    ).fetchone(),
                )
                raise RuntimeError("interrupted between the two process writes")
            return real_write(db, kind, value)

        args = cli.build_parser().parse_args(publish_args(successor, "install-transfer"))
        with (
            patch.object(graph_documents, "write", side_effect=interrupt_source_write),
            self.assertRaisesRegex(RuntimeError, "interrupted between the two process writes"),
        ):
            cli.operate(args, "planning")

        target = self.root / "plans/result.md"
        self.assertEqual(self.approved.read_bytes(), target.read_bytes())
        self.assertEqual(prepared["owned"], publication.identity(target))
        self.run_id = source
        source_before = self.call("history", fresh_process=True)
        self.assertEqual(source_revision, source_before["status"]["revision"])
        self.assertIsNone(source_before["status"]["terminal"])
        self.run_id = successor
        self.assertEqual("pending", self.call("status", fresh_process=True)["transfer"]["outcome"])

        def publish(run_id: str, key: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*CLI, "planning", "run", *publish_args(run_id, key)],
                text=True,
                capture_output=True,
                timeout=20,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            retry = workers.submit(publish, successor, "install-transfer")
            conflict = workers.submit(publish, competing, "competing-transfer")
            winner, loser = retry.result(), conflict.result()
        self.assertEqual(0, winner.returncode, (winner.stdout, winner.stderr))
        self.assertEqual(1, loser.returncode, (loser.stdout, loser.stderr))
        receipt = json.loads(winner.stdout)
        transfer = receipt["transfer"]
        self.assertEqual(
            (source, successor), (transfer["predecessor_id"], transfer["successor_id"])
        )
        self.assertEqual(
            receipt,
            self.call(
                "publish",
                "--reference",
                "owner-transfer-41",
                request="install-transfer",
                fresh_process=True,
            ),
        )
        self.assertEqual(prepared["owned"], publication.identity(target))
        self.call("clean")
        successor_history = self.call("history", fresh_process=True)
        self.assertEqual(transfer, successor_history["status"]["transfer"])
        self.assertEqual(
            1, sum(event["event"] == "publish" for event in successor_history["events"])
        )
        self.run_id = source
        self.call("clean")
        closed = self.call("history", fresh_process=True)
        self.assertEqual("transferred", closed["status"]["terminal"])
        self.assertEqual(transfer, closed["status"]["transfer"])
        self.assertEqual(source_before["attempts"], closed["attempts"])
        self.assertEqual(source_before["facts"]["candidate"], closed["facts"]["candidate"])
        self.assertEqual(source_before["events"], closed["events"][:-1])
        self.assertEqual("transfer", closed["events"][-1]["event"])
        with patch.object(engine, "handlers", return_value={}):
            drifted = self.call("status")
            self.assertEqual("transferred", drifted["action"])
            self.assertEqual("history", drifted["command"][2])
            self.assertEqual(transfer, drifted["transfer"])
            self.assertIn("Draft transferred", drifted["reason"])
        self.run_id = competing
        self.assertEqual(competing_before, self.call("history", fresh_process=True))
        self.run_id = independent
        self.assertEqual(independent_before, self.call("history", fresh_process=True))

    @pytest.mark.level("integration")
    def test_installed_publication_reconciles_when_predecessor_advances(self) -> None:
        self.in_process = True
        source, _, continuation = self.transfer_intake()
        ticket = self.start(*continuation, "--continuation", "implement")
        successor = self.run_id
        self.approved_candidate(ticket)
        prepared = self.call("prepare-publication")
        args = cli.build_parser().parse_args(
            [
                "publish",
                "--workspace",
                str(self.root),
                "--config",
                str(self.config),
                "--run",
                successor,
                "--request",
                "lost-commit",
                "--reference",
                "owner-transfer-41",
            ]
        )
        with (
            patch.object(
                current_database().processes, "save", side_effect=RuntimeError("lost commit")
            ),
            self.assertRaisesRegex(RuntimeError, "lost commit"),
        ):
            cli.operate(args, "planning")
        target = self.root / "plans/result.md"
        self.assertEqual(prepared["owned"], publication.identity(target))

        self.run_id = source
        self.call("pause", "--evidence", "Owner continues deciding this draft")
        source_before = self.call("history", fresh_process=True)
        self.run_id = successor
        # Byte-identical foreign output cannot stand in for the original installed object.
        owned = self.root / "owned-plan.md"
        target.rename(owned)
        target.write_bytes(owned.read_bytes())
        blocked = self.call(
            "publish", "--reference", "owner-transfer-41", request="lost-commit", ok=False
        )
        self.assertIn("revision or draft changed", blocked["error"]["message"])
        target.unlink()
        owned.rename(target)
        wrong_authority = self.call(
            "publish", "--reference", "another-owner-decision", request="lost-commit", ok=False
        )
        self.assertIn("owner acknowledgement", wrong_authority["error"]["message"])

        with patch.object(publication, "install", side_effect=AssertionError("unexpected install")):
            receipt = self.call(
                "publish", "--reference", "owner-transfer-41", request="lost-commit"
            )
        transfer = receipt["transfer"]
        self.assertEqual(
            ("conflict", source, successor),
            (transfer["outcome"], transfer["predecessor_id"], transfer["successor_id"]),
        )
        self.assertIn("revision or draft changed", transfer["reason"])
        self.assertEqual("none", receipt["continuation"])
        self.assertIsNone(receipt["authorization"])
        self.assertEqual(
            receipt,
            self.call(
                "publish",
                "--reference",
                "owner-transfer-41",
                request="lost-commit",
                fresh_process=True,
            ),
        )
        self.call("clean")
        self.assertEqual(prepared["owned"], publication.identity(target))
        history = self.call("history", fresh_process=True)
        self.assertEqual(transfer, history["status"]["transfer"])
        self.assertEqual(transfer["reason"], history["status"]["reason"])
        self.assertEqual("history", history["status"]["command"][2])
        self.assertEqual(1, sum(event["event"] == "publish" for event in history["events"]))
        self.run_id = source
        self.assertEqual(source_before, self.call("history", fresh_process=True))
        self.call("resume", fresh_process=True)

    @pytest.mark.level("integration")
    def test_transfer_rejects_changed_draft_and_unresolved_worker(self) -> None:
        self.in_process = True
        source, _, continuation = self.transfer_intake()
        ticket = self.start(*continuation)
        successor = self.run_id
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        self.run_id = source
        self.call(
            "review",
            "--basis",
            continuation[5],
            "--actor",
            "independent-coordinator",
            "--outcome",
            "needs_work",
            "--evidence",
            "A new decision needs to be captured",
        )
        ticket = self.call("claim")["dispatch"]
        self.call("lost", "--dispatch", ticket, "--evidence", "Delivery not observed")
        self.run_id = successor
        waiting = self.call("publish", "--reference", "owner-transfer-41", ok=False)
        self.assertIn("outstanding predecessor workers", waiting["error"]["message"])
        self.run_id = source
        self.call("stopped", "--dispatch", ticket, "--evidence", "Transport confirmed stop")
        next_ticket = self.call("claim")["dispatch"]
        self.call("review", *self.request_revision(next_ticket, 2))
        source_before = self.call("history")
        self.run_id = successor
        stale = self.call("publish", "--reference", "owner-transfer-41", ok=False)
        self.assertIn("revision or draft changed", stale["error"]["message"])
        self.assertFalse((self.root / "plans/result.md").exists())
        self.call("cancel", "--evidence", "Owner withdrew the stale transfer")
        self.call("clean")
        self.run_id = source
        self.assertEqual(source_before, self.call("history", fresh_process=True))

    @pytest.mark.level("e2e")
    def test_published_plan_becomes_an_independent_decompose_source(self) -> None:
        ticket = self.start(
            "--continuation", "decompose", "--authorization", "owner asks for local tasks"
        )
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        completed = self.call("publish")
        self.call("clean")
        args = [*CLI, "decompose", "run"]
        common = ["--workspace", str(self.root), "--config", str(self.config)]
        started = subprocess.run(
            [
                *args,
                "init",
                *common,
                "--request",
                "separate-bundle",
                "--authorization",
                "owner asks for local tasks",
                "--plan",
                completed["destination"],
                "--destination",
                "tasks/planned",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        follow = json.loads(started.stdout)["run_id"]
        self.assertNotEqual(follow, self.run_id)
        history = subprocess.run(
            [*args, "history", *common, "--run", follow], capture_output=True, text=True, check=True
        )
        locked = json.loads(history.stdout)["subject"]["source_lock"]
        approved = self.call("history")["facts"]["approved"]
        self.assertEqual(
            (approved["plan_id"], approved["revision"]),
            (locked["plan_id"], locked["plan_revision"]),
        )
        self.assertEqual("sha256:" + approved["content_hash"], locked["plan_content_hash"])
        self.assertEqual(
            approved["content_hash"], digest((self.root / completed["destination"]).read_bytes())
        )

    @pytest.mark.level("integration")
    def test_format_success_cannot_open_publication_on_a_redirected_edge(self) -> None:
        definition = self.config.parent / "graphs/planning.yaml"
        definition.write_text(
            definition.read_text()
            .replace("plan_ready, target: review", "plan_ready, target: publish")
            .replace("approved, target: publish", "approved, target: review")
        )
        ticket = self.start()
        self.call(
            "report",
            "--dispatch",
            ticket,
            "--outcome",
            "PLAN_READY",
            "--evidence",
            "Candidate conforms to the draft contract",
            "--file",
            str(self.draft),
        )
        status = self.call("status")
        self.assertEqual("hold", status["action"])
        self.assertIn("Independent approval", status["reason"])
        self.call("prepare-publication", ok=False)
        self.assertFalse((self.root / "plans/result.md").exists())
        self.assertIn("plan_ready", self.call("diagram")["mermaid"])
        self.call("cancel", "--evidence", "Owner cancelled invalid definition")
        self.assertEqual("cancelled", self.call("history")["status"]["terminal"])

    @pytest.mark.level("integration")
    def test_nested_planning_definition_reopens_and_replays_without_ddl(self) -> None:
        self.in_process = True
        repository = current_database().processes
        graph_dir = self.config.parent / "graphs"
        standard = load(graph_dir, "planning")
        self.intake()
        standard_run = self.run_id
        first = self.call("claim", request="pinned-claim")
        with workflow_db.database(self.root) as db:
            schema = db.execute(
                "SELECT type,name,sql FROM sqlite_schema ORDER BY type,name"
            ).fetchall()

        child = "id: nested-fixture\r\nentry: choose\r\nnodes:\r\n  choose: {operation: plan_assignment}\r\n"
        custom = "id: fixture-root\nentry: start\nnodes:\n  start: {call: nested-fixture}\n"
        (graph_dir / "nested-fixture.yaml").write_bytes(child.encode())
        (graph_dir / "fixture-root.yaml").write_bytes(custom.encode())
        definitions = load(graph_dir, "fixture-root")
        self.assertEqual(definitions, {"fixture-root": custom, "nested-fixture": child})
        with workflow_db.database(self.root) as db:
            key = graph_documents.write(db, "process-definitions", definitions)
            changed = definitions | {"nested-fixture": child + "\r\n"}
            self.assertNotEqual(key, graph_documents.write(db, "process-definitions", changed))

        graph_file = graph_dir / "planning.yaml"
        root = standard["planning"].replace("{operation: plan_assignment}", "{call: fixture-root}")
        graph_file.write_bytes(root.encode())
        bad = "bad-definition"
        child_file = graph_dir / "nested-fixture.yaml"
        child_file.rename(graph_dir / "hidden-child.yaml")
        with self.assertRaisesRegex(ValueError, "Cannot load workflow definition nested-fixture"):
            engine.start(self.root, "planning", bad, {}, graph_dir)
        child_file.write_bytes(child.replace("plan_assignment", "bogus").encode())
        with self.assertRaisesRegex(ValueError, "unknown operation"):
            engine.start(self.root, "planning", bad, {}, graph_dir)
        self.assertFalse(repository.exists(self.root, engine.identifier("planning", bad)))
        child_file.write_bytes(child.encode())
        self.run_id = ""
        self.intake()
        nested = self.call("claim", request="pinned-claim")
        self.assertEqual((nested["action"], nested["role"]), (first["action"], first["role"]))
        self.assertNotEqual(self.run_id, standard_run)
        before = repository.get(self.root, self.run_id)
        transitions = repository.history(self.root, self.run_id)
        first_transitions = repository.history(self.root, standard_run)
        self.assertEqual(
            [(row["revision"], row["request"], row["event"]) for row in transitions],
            [(row["revision"], row["request"], row["event"]) for row in first_transitions],
        )
        self.assertEqual(before.handlers, repository.get(self.root, standard_run).handlers)
        graph_dir.rename(graph_dir.with_name("unavailable-graphs"))
        replay = self.call("claim", request="pinned-claim", fresh_process=True)
        self.assertEqual((replay["action"], replay["dispatch"]), ("reconcile", nested["dispatch"]))
        self.assertEqual(replay["receipt"], nested)
        self.assertEqual(repository.get(self.root, self.run_id), before)
        self.assertEqual(repository.history(self.root, self.run_id), transitions)
        self.assertEqual(before.definitions, {"planning": root, **definitions})
        self.assertEqual(repository.get(self.root, standard_run).definitions, standard)
        with workflow_db.database(self.root) as db:
            self.assertEqual(graph_documents.read(db, "process-definitions", key), definitions)
            self.assertEqual(
                db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name").fetchall(),
                schema,
            )

        with patch.object(engine, "handlers", return_value={"drift": "changed"}):
            self.assertIn("handlers changed", self.call("claim", ok=False)["error"]["message"])
        with self.assertRaisesRegex(Invalid, "belongs to another process"):
            engine.change(
                self.root, "decompose", self.run_id, "wrong-owner", "claim", {}, lambda *_: {}
            )
        with self.assertRaises(ValueError):
            ProcessRun.model_validate(before.model_dump() | {"process": "fixture-root"})
        self.assertEqual(repository.history(self.root, self.run_id), transitions)

    @pytest.mark.level("integration")
    def test_questions_resume_the_same_architect_and_explorer(self) -> None:
        self.in_process = True
        unrelated = self.f.init()
        ticket = self.start()
        for outcome in ("NEEDS_USER_DECISION", "BLOCKED_REQUIREMENTS"):
            self.call(
                "report",
                "--dispatch",
                ticket,
                "--outcome",
                outcome,
                "--evidence",
                "Need the owner scope or source",
            )
            self.assertEqual("answer", self.call("status")["action"])
            self.assertFalse((self.root / "plans/result.md").exists())
            self.call(
                "answer", "--reference", "owner-11", "--evidence", "Inspect the playback binding"
            )
            resumed = self.call("status", fresh_process=True)["dispatch"]
            self.assertEqual(
                (ticket, "architect", "architect-one"),
                (resumed["dispatch"], resumed["role"], resumed["handle"]),
            )
        self.call("question", "--evidence", "Where does playback select and call the handler?")
        explorer = self.call("claim")["dispatch"]
        self.call("bind", "--dispatch", explorer, "--handle", "researcher-one")
        self.call(
            "note",
            "--dispatch",
            explorer,
            "--evidence",
            "Located entry",
            "--cite",
            "lib/example.dart:1",
        )
        self.call(
            "report",
            "--dispatch",
            explorer,
            "--outcome",
            "BLOCKED_EXTERNAL_SOURCE",
            "--source",
            "behavior.py",
            "--evidence",
            "Missing call site",
        )
        self.call("answer", "--reference", "owner-12", "--evidence", "Source made available")
        resumed = self.call("status", fresh_process=True)["dispatch"]
        self.assertEqual(
            (explorer, "code-explorer", "researcher-one"),
            (resumed["dispatch"], resumed["role"], resumed["handle"]),
        )
        (self.root / "behavior.py").write_text("def choose():\n    return playback()\n")
        self.call(
            "report",
            "--dispatch",
            explorer,
            "--outcome",
            "ANALYSIS_READY",
            "--cite",
            "behavior.py:1",
            "--cite",
            "behavior.py:2",
            "--evidence",
            "choose invokes playback",
        )
        resumed = self.call("status", fresh_process=True)["dispatch"]
        self.assertEqual(
            (ticket, "architect", "architect-one"),
            (resumed["dispatch"], resumed["role"], resumed["handle"]),
        )
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        proof = self.call("publish", fresh_process=True)
        self.assertEqual("none", proof["continuation"])
        self.assertEqual(self.approved.read_bytes(), (self.root / "plans/result.md").read_bytes())
        self.assertEqual(unrelated, self.f.ledger.read())

    @pytest.mark.level("integration")
    def test_replacement_recovers_after_original_saved_and_before_installation(self) -> None:
        target = self.root / "result.md"
        target.write_text("approved previous version")
        op = publication.prepare(
            self.root,
            "result.md",
            {"content": "approved new version"},
            publication.identity(target),
            directory=False,
        )
        staged = self.root / op["staged"]
        publication.move_new(target, staged.with_name("previous"))
        self.assertFalse(target.exists())
        result = publication.install(self.root, op)
        self.assertEqual("approved new version", target.read_text())
        self.assertEqual(result, publication.install(self.root, op))
        publication.release(self.root, op)
        self.assertFalse(staged.parent.exists())

    @pytest.mark.level("integration")
    def test_cancel_restores_half_published_plan_and_clean_releases_stage(self) -> None:
        self.in_process = True
        target = self.root / "plans/result.md"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(self.approved.read_bytes())
        self.draft.write_text(
            PLAN.replace("revision: 1", "revision: 2", 1).replace(
                "payment opens with a valid chain",
                "payment opens with a valid chain and a valid payment host",
            )
        )
        self.approved.write_text(
            self.draft.read_text()
            .replace("status: draft", "status: approved", 1)
            .replace("approved_revision: none", "approved_revision: 2", 1)
        )
        original = publication.identity(target)
        assert original is not None
        ticket = self.start("--previous", original["digest"])
        self.call("pause", "--evidence", "Owner requested pause")
        held = self.call("packet", "--dispatch", ticket, "--handle", "architect-one")
        self.assertEqual("wait", held["action"])
        self.assertNotIn("context", held)
        self.call("resume")
        args = cli.build_parser().parse_args(
            [
                "packet",
                "--workspace",
                str(self.root),
                "--run",
                self.run_id,
                "--dispatch",
                ticket,
                "--handle",
                "architect-one",
            ]
        )
        with patch.object(engine, "handlers", return_value={}):
            self.assertIn("Restore", cli.operate(args, "planning")["reason"])
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        op = self.call("history")["facts"]["publication"]
        stage = self.root / op["staged"]
        publication.move_new(target, stage.with_name("previous"))
        self.call("cancel", "--evidence", "Owner cancelled", fresh_process=True)
        self.assertEqual(original, publication.identity(target))
        self.call("clean", fresh_process=True)
        self.call("clean")
        self.assertFalse(stage.parent.exists())
        self.call("publish", ok=False, fresh_process=True)

    @pytest.mark.level("integration")
    def test_equal_foreign_publication_and_changed_previous_plan_are_preserved(self) -> None:
        ticket = self.start()
        self.approved_candidate(ticket)
        self.call("prepare-publication")
        path = self.root / "plans/result.md"
        path.write_bytes(self.approved.read_bytes())
        original = path.stat().st_ino
        self.call("publish", ok=False)
        self.assertEqual(original, path.stat().st_ino)
        self.assertEqual("publish", self.call("status")["action"])
        prepared = publication.prepare(
            self.root,
            "plans/result.md",
            {"content": "new"},
            publication.identity(path),
            directory=False,
        )
        path.write_text("external")
        with self.assertRaisesRegex(ValueError, "edited"):
            publication.install(self.root, prepared)
        self.assertEqual("external", path.read_text())
