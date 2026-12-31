"""Exercise the standalone Retro ticket and its two registry authorities."""

import argparse
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from factory.database.sqlite import graph_documents, sqlite_export_feed, workflow_db
from factory.database.sqlite import sqlite_process_repository as processes
from factory.paths import FACTORY_ROOT
from factory.processes.records import Process, ProcessRun, ProcessState
from factory.processes.retro_run import build_parser, operate
from factory.runtime.observability.projection import observe
from factory.runtime.observability.timeline import timeline
from factory.runtime.workflow_core import Invalid


@pytest.mark.level("integration")
class RetroRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "AGENTS.md").write_text("Fixture project rules.")
        (self.root / "session.md").write_text("Targeted tests ran; no full check was assigned.")

    def call(self, *args: str) -> dict[str, Any]:
        parser = build_parser(argparse.ArgumentParser())
        return operate(
            parser.parse_args(
                [
                    *args,
                    "--workspace",
                    str(self.root),
                    "--config",
                    str(FACTORY_ROOT / "factory.yaml"),
                ]
            )
        )

    def test_json_selectors_keep_text_identity_and_insertion_order(self) -> None:
        scope = "scope.'\u2603"
        cases: list[tuple[str, Process, object]] = [
            ("cycle-z", "self-improvement", scope),
            ("cycle-no", "self-improvement", [scope]),
            ("retro-other", "meta-retro", scope),
            ("cycle-a", "self-improvement", scope),
        ]
        for run_id, process, key in cases:
            run = ProcessRun(
                run_id=run_id,
                process=process,
                subject={
                    "scope_key": key,
                    "ignored": [],
                    "arrivals": [],
                    "since": None,
                    "enumerated_sources": [],
                    "enumerated": [],
                    "source_gaps": [],
                },
                state=ProcessState(phase="intake"),
                definitions={},
                handlers={},
                revision=0,
            )
            processes.create(self.root, run)
            if run_id == "cycle-a":
                run.state.terminal = "completed"
                processes.save(self.root, run, "finish", "finish", "finish", {})
        evidence = [
            processes.add_review_evidence(
                self.root, key, request, {"kind": "incident", "value": True}
            )
            for key, request in ((scope, "z"), ("other", "other"), (scope, "a"))
        ]
        self.assertEqual(
            processes.add_review_evidence(
                self.root, scope, "z", {"value": True, "kind": "incident"}
            ),
            evidence[0],
        )
        with self.assertRaisesRegex(Invalid, "another input"):
            processes.add_review_evidence(self.root, scope, "z", {"value": 1, "kind": "incident"})
        request = "request.'\u2603"
        self.assertEqual(
            processes.review_request(self.root, request, "owner", active_run="cycle-z"), "cycle-z"
        )
        self.assertEqual(processes.review_request(self.root, request, "owner"), "cycle-z")
        with self.assertRaisesRegex(Invalid, "different authority"):
            processes.review_request(self.root, request, "other", active_run="cycle-a")

        with workflow_db.database(self.root) as db:
            graph_documents.write(db, "review-evidence", {"scope": [scope]})
            graph_documents.write(db, "review-request", {"request": [request]})

            def ordered_documents(kind: str) -> list[tuple[str, Any]]:
                return [
                    (key, graph_documents.read(db, kind, key))
                    for (key,) in db.execute(
                        "SELECT id FROM graph_documents WHERE kind=? ORDER BY rowid", (kind,)
                    )
                ]

            reference_cycles = [
                run_id
                for run_id, subject in db.execute(
                    "SELECT run_id,subject_id FROM process_runs WHERE process='self-improvement' ORDER BY rowid"
                )
                if cast(dict[str, Any], graph_documents.read(db, "process-subject", subject))[
                    "scope_key"
                ]
                == scope
            ]
            reference_evidence = [
                key
                for key, value in ordered_documents("review-evidence")
                if value["scope"] == scope
            ]
            reference_request = [
                value["run"]
                for _, value in ordered_documents("review-request")
                if value["request"] == request
            ]
        cycles = processes.review_cycles(self.root, scope)
        self.assertEqual([r["run_id"] for r in cycles], reference_cycles)
        self.assertEqual(reference_cycles, ["cycle-z", "cycle-a"])
        self.assertEqual([r["busy"] for r in cycles], [True, False])
        self.assertEqual(
            [r["reference"] for r in processes.review_evidence(self.root, scope)],
            reference_evidence,
        )
        self.assertEqual(reference_evidence, [evidence[0], evidence[2]])
        self.assertEqual(reference_request, ["cycle-z"])
        with workflow_db.database(self.root) as db:
            graph_documents.write(
                db, "review-request", {"request": request, "authority": "owner", "run": "cycle-a"}
            )
        with self.assertRaisesRegex(Invalid, "multiple Review bindings"):
            processes.review_request(self.root, request, "owner", active_run="cycle-a")
        with workflow_db.database(self.root) as db:
            db.execute(
                "UPDATE graph_documents SET payload=? WHERE id=?",
                (json.dumps({"scope": scope, "about": "corrupted"}), evidence[0]),
            )
        with self.assertRaisesRegex(Invalid, "digest mismatch"):
            processes.review_evidence(self.root, scope)

    def test_receipt_and_history_reject_rebound_scalar_process_result(self) -> None:
        run = processes.create(
            self.root,
            ProcessRun(
                run_id="retro-result-shape",
                process="meta-retro",
                subject={},
                definitions={},
                handlers={},
                state=ProcessState(phase="intake"),
                revision=0,
            ),
        )
        result = {"note": ["fixture", True, 1]}
        processes.save(self.root, run, "request", "command", "event", result)
        for _ in range(2):
            self.assertEqual(processes.receipt(self.root, run.run_id, "request", "command"), result)
        self.assertEqual(processes.history(self.root, run.run_id)[0]["result"], result)
        with workflow_db.database(self.root) as db:
            other = graph_documents.write(db, "process-result", 42)
            self.assertEqual(graph_documents.read(db, "process-result", other), 42)
            db.execute(
                "UPDATE process_transitions SET result_id=? WHERE run_id=? AND revision=1",
                (other, run.run_id),
            )
        with self.assertRaisesRegex(Invalid, "Process result must be an object"):
            processes.receipt(self.root, run.run_id, "request", "command")
        with self.assertRaisesRegex(Invalid, "Process result must be an object"):
            processes.history(self.root, run.run_id)
        self.assertEqual(processes.get(self.root, run.run_id).revision, 1)

    def test_only_bound_ticket_returns_scoped_report_and_stable_receipt(self) -> None:
        authorized = self.enterContext(
            patch("factory.runtime.observability.export_policy.enabled", return_value=True)
        )
        for mode in ("analysis-only", "record"):
            with self.subTest(mode=mode):
                authorized.return_value = True
                flag = ["--analysis-only"] if mode == "analysis-only" else []
                opened = self.call("init", "--request", mode, "--source-file", "session.md", *flag)
                run_id = opened["run_id"]
                run = ["--run", run_id]
                ticket = self.call("claim", *run, "--request", "first")
                self.assertEqual(ticket["role"], "retro")
                replay = self.call("claim", *run, "--request", "first")
                self.assertEqual(
                    (replay["action"], replay["dispatch"]), ("reconcile", ticket["dispatch"])
                )
                self.assertEqual(
                    "reconcile", self.call("claim", *run, "--request", "second")["action"]
                )
                retry = [
                    "not-sent",
                    *run,
                    "--dispatch",
                    ticket["dispatch"],
                    "--request",
                    "not-sent",
                    "--evidence",
                    "Original send absent from transport",
                ]
                confirmed = self.call(*retry)
                self.assertEqual(
                    (confirmed["action"], confirmed["dispatch"], confirmed["model"]),
                    ("spawn", ticket["dispatch"], ticket["model"]),
                )
                replay = self.call(*retry)
                self.assertEqual(replay["action"], "reconcile")
                self.assertEqual(replay["receipt"], confirmed)
                identity = [*run, "--dispatch", ticket["dispatch"], "--handle", "worker"]
                with self.assertRaisesRegex(Invalid, "bound"):
                    self.call("packet", *identity)
                self.call("bind", *identity, "--request", "binding")
                self.assertEqual(self.call(*retry)["handle"], "worker")
                if mode == "record":
                    # One transition outside opt-in leaves this cycle local.
                    authorized.return_value = False
                    self.call("claim", *run, "--request", "mixed")
                    authorized.return_value = True
                rebound = self.call("claim", *run, "--request", "first")
                self.assertEqual((rebound["action"], rebound["handle"]), ("reconcile", "worker"))
                packet = self.call("packet", *identity)
                (source,) = packet["sources"]
                (ref,) = source["evidence"]
                self.assertTrue(ref.startswith("session.md#"))
                self.assertNotIn("run_id", source["facts"])
                observation = dict(
                    source_id=source["source_id"],
                    process="session",
                    episode="no-full-check",
                    evidence="another-file",
                    operation="testing",
                    condition="before handoff",
                    symptom="Full check not assigned",
                    rationale="The session lists only targeted tests.",
                    outcome="skipped",
                )
                content = dict(
                    dispatch=ticket["dispatch"],
                    variant=packet["variant"],
                    mode=mode,
                    summary="The named file records a missing check.",
                    observations=[observation],
                )
                path = self.root / "report.json"
                args = ["report", *identity, "--report", str(path), "--request", "submit"]
                path.write_text(json.dumps(content))
                with self.assertRaises(ValueError):
                    self.call(*args)
                observation["evidence"] = ref
                path.write_text(json.dumps(content))
                usage_file = self.root / "usage.json"
                usage_file.write_text(
                    json.dumps(
                        [
                            {
                                "session": "worker",
                                "request": "response-1",
                                "basis": "claude",
                                "provider": "fixture-provider",
                                "model": "fixture-model",
                                "usage": {
                                    "input_tokens": 10,
                                    "cache_read_input_tokens": 0,
                                    "cache_creation_input_tokens": 4,
                                    "output_tokens": 2,
                                },
                            }
                        ]
                    )
                )
                result = self.call(*args, "--usage-file", str(usage_file))
                self.assertEqual(result, self.call(*args, "--usage-file", str(usage_file)))
                status = self.call("status", *run)
                self.assertEqual(status["terminal"], "completed")
                self.assertEqual(status["usage"]["tokens"], 16)
                self.assertEqual(
                    status["usage"]["token_coverage"]["derived_total_tokens"],
                    {"observed": 16, "observations": 1},
                )
                _, native = timeline(
                    self.root, run_id, ticket["dispatch"], reader=sqlite_export_feed
                )
                self.assertEqual(native.attributes["factory.usage.uncached_input_tokens"], 10)
                self.assertEqual(native.attributes["gen_ai.usage.output_tokens"], 2)
                self.assertEqual(result["receipt"] is None, mode == "analysis-only")
                self.assertEqual(
                    (self.root / ".factory/memory/retro.sqlite3").exists(), mode == "record"
                )
                store = (self.root / workflow_db.DATABASE).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(store, uri=True)) as db:
                    queued = db.execute(
                        "SELECT count(*) FROM telemetry_feed WHERE kind='process_usage' AND ref=?",
                        (run_id,),
                    ).fetchone()
                    self.assertEqual(queued, (int(mode == "analysis-only"),))
                    db.executescript((FACTORY_ROOT / "tooling/examples/usage.sql").read_text())
                    db.execute(
                        "INSERT INTO factory_usage_rates VALUES ('fixture-provider','fixture-model','TEST',2,1,3,4)"
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT source,amount,currency FROM factory_usage_costs WHERE run_id=?",
                            (run_id,),
                        ).fetchall(),
                        [("estimated", 0.00004, "TEST")],
                    )
        exported = sqlite_export_feed.next_event(self.root, 0, 100)
        assert exported is not None
        self.assertEqual(
            [item.name for item in observe(exported.observation)],
            [
                "factory.process.usage",
                "factory.native.usage",
            ],
        )

    def test_missing_source_and_old_report_keep_the_original_scope(self) -> None:
        source = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (source / "review.md").write_text(
            "Old reviewer reported a failure; no primary result attached."
        )
        (self.root / "review.md").write_text("Unrelated current controller evidence")
        for request, selector, expected in (
            (
                "old",
                ["--source-file", "review.md", "--source-process", "saved-report"],
                "saved-report",
            ),
            ("missing-file", ["--source-file", "missing.md"], None),
            ("missing-run", ["--source-run", "run-missing"], None),
            ("no-incident", [], None),
        ):
            with self.subTest(request=request):
                run = self.call(
                    "init",
                    "--request",
                    request,
                    "--source-workspace",
                    str(source),
                    "--analysis-only",
                    *selector,
                )["run_id"]
                ticket = self.call("claim", "--run", run, "--request", "claim")["dispatch"]
                bound = ["--run", run, "--dispatch", ticket, "--handle", "agent"]
                self.call("bind", *bound, "--request", "bind")
                packet = self.call("packet", *bound)
                self.assertEqual(packet["source_workspace"], str(source))
                if expected is None:
                    self.assertTrue(packet["gaps"])
                    self.assertEqual([], packet["sources"])
                else:
                    (material,) = packet["sources"]
                    checksum = hashlib.sha256((source / "review.md").read_bytes()).hexdigest()
                    self.assertEqual(material["process"], expected)
                    self.assertEqual(material["evidence"], [f"review.md#{checksum}"])
                    self.assertNotIn("run_id", material["facts"])

    def test_two_source_checkouts_with_the_same_filename_have_distinct_episodes(self) -> None:
        keys = []
        for name in ("first", "second"):
            folder = self.root / name
            folder.mkdir()
            (folder / "session.md").write_text("Independent episode")
            run = self.call(
                "init",
                "--request",
                name,
                "--source-workspace",
                str(folder),
                "--source-file",
                "session.md",
            )["run_id"]
            ticket = self.call("claim", "--run", run, "--request", "claim")["dispatch"]
            args = ["--run", run, "--dispatch", ticket, "--handle", "retro"]
            self.call("bind", *args, "--request", "bind")
            keys.append(self.call("packet", *args)["sources"][0]["source_id"])
        self.assertNotEqual(*keys)

    def test_changed_file_is_not_delivered_as_the_pinned_source(self) -> None:
        run = self.call("init", "--source-file", "session.md", "--request", "one")["run_id"]
        ticket = self.call("claim", "--run", run, "--request", "claim")["dispatch"]
        identity = ["--run", run, "--dispatch", ticket, "--handle", "worker"]
        self.call("bind", *identity, "--request", "bind")
        (self.root / "session.md").write_text("Different incident")
        with self.assertRaisesRegex(Invalid, "source changed"):
            self.call("packet", *identity)
