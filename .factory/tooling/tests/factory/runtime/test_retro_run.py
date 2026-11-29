"""Exercise the standalone Retro ticket and its two registry authorities."""

import argparse
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from factory.database.sqlite import sqlite_export_feed, workflow_db
from factory.paths import FACTORY_ROOT
from factory.processes.retro_run import build_parser, operate
from factory.runtime.observability.projection import observe
from factory.runtime.observability.timeline import timeline
from factory.runtime.workflow_core import Invalid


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
                self.assertEqual(self.call(*retry)["action"], "reconcile")
                identity = [*run, "--dispatch", ticket["dispatch"], "--handle", "worker"]
                with self.assertRaisesRegex(Invalid, "bound"):
                    self.call("packet", *identity)
                self.call("bind", *identity, "--request", "binding")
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
        _, exported = sqlite_export_feed.next_observation(self.root, 0, 100) or (None, None)
        assert exported is not None
        self.assertEqual(
            [item.name for item in observe(exported)],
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
