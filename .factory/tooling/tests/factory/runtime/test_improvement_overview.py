"""Manual overview, durable worker reconciliation and source cursor through the public entry."""

import argparse
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from factory.database.provider import current_database
from factory.paths import FACTORY_ROOT
from factory.processes import improvement_run, retro_run
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.retro.overview import Overview, SourceEvent, select
from factory.runtime.workflow_config import load_config


class ManualOverviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = FACTORY_ROOT / "factory.yaml"
        self.project = load_config(self.config)["_project"]["data"]
        (self.root / "AGENTS.md").write_text("Fixture project rules.", encoding="utf-8")
        for doc in self.project["documents"].values():
            path = self.root / doc["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Fixture project contract.", encoding="utf-8")

    def call(self, *args: str, standalone: bool = False) -> dict[str, Any]:
        argv = ["--workspace", str(self.root), "--config", str(self.config), *args]
        if standalone:
            return retro_run.operate(
                retro_run.build_parser(argparse.ArgumentParser()).parse_args(argv)
            )
        return improvement_run.operate(
            improvement_run.build_parser(argparse.ArgumentParser()).parse_args(argv)
        )

    def cli(self, *args: str) -> dict[str, Any]:
        argv = [
            str(FACTORY_ROOT / "tooling/bin/cli"),
            "self-improvement",
            "run",
            *args,
            "--workspace",
            str(self.root),
            "--config",
            str(self.config),
            "--json",
        ]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=True)
        data: dict[str, Any] = json.loads(result.stdout)
        return data

    def json_file(self, name: str, value: object) -> str:
        file = self.root / name
        file.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return str(file)

    def evidence(
        self,
        run: str,
        key: str,
        *,
        kind: str = "incident",
        opening: str | None = None,
        description: str = "Source failure",
    ) -> str:
        name = key + ".md"
        (self.root / name).write_text(description, encoding="utf-8")
        data = {
            "run_id": run,
            "process": "self-improvement",
            "file": name,
            "kind": kind,
            "description": description,
        }
        if opening:
            data["key"] = opening
        payload = self.json_file(key + ".json", data)
        return str(self.call("evidence", "--request", key, "--payload", payload)["evidence"])

    def bind(self, run: str, *, standalone: bool = False) -> tuple[list[str], dict[str, Any]]:
        ticket = self.call("claim", "--run", run, "--request", "reserve", standalone=standalone)
        bound = ["--run", run, "--handle", "observed-worker", "--dispatch", ticket["dispatch"]]
        self.call("bind", *bound, "--request", "bind", standalone=standalone)
        return bound, self.call("packet", *bound, standalone=standalone)

    def submit(
        self,
        bound: list[str],
        packet: dict[str, Any],
        covered: list[str],
        observations: list[dict[str, Any]] | None = None,
        *,
        standalone: bool = False,
    ) -> dict[str, Any]:
        data = {
            "dispatch": packet["dispatch"],
            "variant": packet["variant"],
            "mode": packet["mode"],
            "summary": "Reviewed the primary evidence",
            "observations": observations or [],
        }
        args = [
            "report",
            *bound,
            "--request",
            "accept",
            "--report",
            self.json_file("report.json", data),
        ]
        for run in covered:
            args.extend(["--reviewed-run", run])
        return self.call(*args, standalone=standalone)

    def test_competing_chats_partial_report_and_late_arrival(self) -> None:
        for i in range(7):
            self.evidence("source-" + str(i), "event-" + str(i))
        with ThreadPoolExecutor(2) as threads:
            cycles = list(
                threads.map(lambda chat: self.cli("init", "--request", chat), ("one", "two"))
            )
        self.assertEqual(cycles[0]["run_id"], cycles[1]["run_id"])
        run = cycles[0]["run_id"]
        self.assertEqual(cycles[0]["queue_size"], 7)
        self.assertEqual(cycles[0]["selected"], ["source-" + str(i) for i in range(5)])
        with ThreadPoolExecutor(2) as threads:
            tickets = list(
                threads.map(
                    lambda req: self.cli("claim", "--run", run, "--request", req), ("a", "b")
                )
            )
        self.assertEqual({t["action"] for t in tickets}, {"spawn", "reconcile"})
        self.assertEqual(tickets[0]["dispatch"], tickets[1]["dispatch"])
        dispatch = tickets[0]["dispatch"]
        args = ["--run", run, "--dispatch", dispatch]
        self.assertEqual(self.call("claim", "--run", run, "--request", "a")["action"], "reconcile")
        self.assertEqual(
            self.call(
                "not-sent", *args, "--request", "confirm", "--evidence", "transport queue empty"
            )["dispatch"],
            dispatch,
        )
        self.assertEqual(
            self.call(
                "not-sent", *args, "--request", "confirm", "--evidence", "transport queue empty"
            )["action"],
            "reconcile",
        )
        self.call("lost", *args, "--request", "lost", "--evidence", "send receipt missing")
        current = self.call("init", "--request", "third")
        self.assertEqual((current["run_id"], current["transport"]), (run, "status-unknown"))
        bound = args + ["--handle", "observed-worker"]
        self.call("bind", *bound, "--request", "seen")
        packet = self.call("packet", *bound)
        self.assertTrue(packet["weekly"]["source-3"])
        result = self.submit(bound, packet, ["source-0", "source-1"])
        self.assertEqual(result["remaining"], 5)
        self.assertEqual(self.call("init", "--request", "third")["run_id"], run)
        self.evidence("source-7", "event-7")
        cycle = self.call("init", "--request", "next")
        self.assertEqual(cycle["selected"], ["source-" + str(i) for i in range(2, 7)])

    def test_archive_gap_rechecks_and_targeted_review_preserve_general_cursor(self) -> None:
        for i in range(10):
            self.evidence("source-" + str(i), "event-" + str(i))
        file = self.root / "event-2.md"
        original = file.read_bytes()
        file.unlink()
        first = self.call("init", "--request", "first")
        self.assertEqual(first["selected"], ["source-0", "source-1", "source-3", "source-4"])
        self.assertIn("source-2", first["gaps"])
        self.submit(*self.bind(first["run_id"]), first["selected"])
        for i in range(2):
            targeted = self.call(
                "init",
                "--request",
                "target-" + str(i),
                "--source-run",
                "source-8",
                "--analysis-only",
            )
            self.submit(*self.bind(targeted["run_id"]), [])
        second = self.call("init", "--request", "second")
        self.assertEqual(second["selected"], ["source-" + str(i) for i in range(5, 10)])
        self.submit(*self.bind(second["run_id"]), second["selected"])
        missing = self.call("init", "--request", "still-missing")
        self.assertEqual((missing["outcome"], missing["selected"]), ("incomplete", []))
        file.write_bytes(original)
        restored = self.call("init", "--request", "restored")
        self.assertEqual(restored["selected"], ["source-2"])
        self.submit(*self.bind(restored["run_id"]), ["source-2"])
        for request in ("empty-1", "empty-2"):
            result = self.call("init", "--request", request)
            self.assertEqual((result["outcome"], result["role"]), ("no-new-events", None))

    def test_failed_listing_retains_other_sources_and_distinct_live_questions(self) -> None:
        for i in range(6):
            self.evidence("source-" + str(i), "note-" + str(i))
        jobs = current_database().teacher
        job = TeacherJob(kind="user", incident="source-9", source="owner", waiting_for="Proceed?")
        key = job.key()
        jobs.enqueue_once(self.root, key, lambda: job)
        opening = job.question_key(key)
        assert opening
        self.evidence(
            "source-9", "first-q", kind="owner-question", opening=opening, description="Proceed?"
        )
        self.evidence(
            "source-9", "second-q", kind="owner-question", opening="second", description="Proceed?"
        )
        with patch(
            "factory.database.sqlite.sqlite_history_repository.census",
            side_effect=OSError("index unavailable"),
        ):
            cycle = self.call("init", "--request", "partial")
        self.assertEqual(cycle["gaps"]["workflow-list"], "index unavailable")
        self.assertEqual(cycle["selected"], ["source-" + str(i) for i in range(5)])
        self.assertEqual({q["key"] for q in cycle["questions"]}, {opening, "second"})
        self.assertEqual(len(cycle["questions"]), 2)
        self.submit(*self.bind(cycle["run_id"]), cycle["selected"])
        self.evidence("source-9", "answer", kind="owner-answer", opening="second")
        returned = self.call("status", "--run", cycle["run_id"])
        self.assertEqual([q["key"] for q in returned["questions"]], [opening])

        job.waiting_for = None
        jobs.update(self.root, key, job)
        self.assertEqual(self.call("status", "--run", cycle["run_id"])["questions"], [])
        # Replaying the original ingress must not reopen the now-answered Teacher question.
        self.evidence(
            "source-9", "first-q", kind="owner-question", opening=opening, description="Proceed?"
        )
        self.assertEqual(self.call("status", "--run", cycle["run_id"])["questions"], [])

    def test_same_primary_and_registry_on_standalone_embedded_and_import(self) -> None:
        file = self.root / "incident.md"
        file.write_text("Worker repeated a check.", encoding="utf-8")
        scoped = ["--source-file", "incident.md"]
        standalone = self.call("init", "--request", "standalone", *scoped, standalone=True)
        bound, packet = self.bind(standalone["run_id"], standalone=True)
        source = packet["sources"][0]
        observation = {
            "source_id": source["source_id"],
            "episode": "one",
            "process": "session",
            "evidence": source["evidence"][0],
            "operation": "check",
            "condition": "handoff",
            "symptom": "repeat",
            "rationale": "Logged twice",
            "outcome": "failure",
        }
        expected = self.submit(bound, packet, [], [observation], standalone=True)["receipt"][
            "observations"
        ][0]["finding_id"]
        embedded = self.call("init", "--request", "embedded", *scoped)
        bound, other = self.bind(embedded["run_id"])
        self.assertEqual(
            (packet["profile"], packet["sources"]), (other["profile"], other["sources"])
        )
        expected_model = {"id": "gpt-6.2-sol", "effort": "medium"}
        self.assertEqual(expected_model, packet["context"]["model"])
        self.assertEqual(expected_model, other["context"]["model"])
        self.assertEqual(self.submit(bound, other, [], [observation])["finding_ids"], [expected])
        self.assertEqual(self.call("status", "--run", embedded["run_id"])["role"], "judge")
        imported = self.call("init", "--request", "imported", "--report-run", standalone["run_id"])
        self.assertEqual((imported["role"], imported["finding_ids"]), ("judge", [expected]))
        judge = self.call("claim", "--run", imported["run_id"], "--request", "judge-reserve")
        self.assertEqual(
            ("judge", "judge", expected_model), (judge["role"], judge["profile"], judge["model"])
        )
        with self.assertRaisesRegex(ValueError, "independent"):
            self.call(
                "bind",
                "--run",
                imported["run_id"],
                "--request",
                "judge-bind",
                "--dispatch",
                judge["dispatch"],
                "--handle",
                "observed-worker",
            )
        history = self.call("history", "--run", imported["run_id"])
        self.assertEqual([row["event"] for row in history["history"]], ["prepare", "claim"])

    def test_thirty_runs_and_empty_analysis_do_not_consume_the_first_batch(self) -> None:
        for i in range(30):
            self.evidence(f"source-{i:02}", f"evidence-{i:02}")
        preview = self.call("init", "--request", "analysis", "--analysis-only")
        self.submit(*self.bind(preview["run_id"]), preview["selected"])
        with self.subTest("first persisted batch"):
            first = self.call("init", "--request", "first")
            self.assertEqual(first["selected"], [f"source-{i:02}" for i in range(5)])
            returned = self.submit(*self.bind(first["run_id"]), first["selected"])
            self.assertEqual(
                (first["queue_size"], len(returned["reviewed"]), returned["remaining"]), (30, 5, 25)
            )
        next_batch = self.call("init", "--request", "second")
        self.assertEqual(next_batch["selected"], [f"source-{i:02}" for i in range(5, 10)])

    def test_alternate_profiles_change_tickets_with_same_graph(self) -> None:
        from tests.fixture_bundle import ROOT

        data = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        for role in ("retro", "judge"):
            group = data["agent_workers"][role]
            group["profiles"] = {
                role: {"model": group.pop("model")},
                f"other-{role}": {"model": "terra"},
            }
            group["default_profile"] = role
        data["self_improvement"] = {"retro": "other-retro", "selection_judge": "other-judge"}
        config = self.enterContext(
            tempfile.NamedTemporaryFile(dir=ROOT, suffix=".yaml", mode="w", encoding="utf-8")
        )
        yaml.safe_dump(data, config)
        config.flush()
        (self.root / "sample.md").write_text("Actual sample", encoding="utf-8")
        expected = {"main": ("retro", "judge"), "other": ("other-retro", "other-judge")}
        for name, profiles in expected.items():
            if name == "other":
                self.config = Path(config.name)
                self.assertEqual("judge", load_config(self.config)["_defaults"]["judge"])
                standalone = self.call(
                    "init",
                    "--request",
                    "alternate-retro",
                    "--source-file",
                    "sample.md",
                    "--analysis-only",
                    standalone=True,
                )
                identity, retro = self.bind(standalone["run_id"], standalone=True)
                self.assertEqual("other-retro", retro["profile"])
                self.assertEqual(
                    {"id": "gpt-6.1-terra", "effort": "high"}, retro["context"]["model"]
                )
                self.submit(identity, retro, [], standalone=True)
            opened = self.call(
                "init", "--request", name, "--variant", "test", "--source-file", "sample.md"
            )
            bound, packet = self.bind(opened["run_id"])
            self.assertEqual(packet["profile"], profiles[0])
            expected_model = (
                {"id": "gpt-6.1-terra", "effort": "high"}
                if name == "other"
                else {"id": "gpt-6.2-sol", "effort": "medium"}
            )
            self.assertEqual(expected_model, packet["context"]["model"])
            source = packet["sources"][0]
            obs = {
                "source_id": source["source_id"],
                "episode": name,
                "process": "session",
                "operation": "test",
                "condition": "handoff",
                "symptom": "repeat",
                "evidence": source["evidence"][0],
                "rationale": "Primary sample",
                "outcome": "failure",
            }
            self.submit(bound, packet, [], [obs])
            judge = self.call("claim", "--run", opened["run_id"], "--request", "selection")
            self.assertEqual((judge["role"], judge["profile"]), ("judge", profiles[1]))
            self.assertEqual(expected_model, judge["model"])
            identity = [
                "--run",
                opened["run_id"],
                "--dispatch",
                judge["dispatch"],
                "--handle",
                "separate-judge",
            ]
            self.call("bind", *identity, "--request", "bind-selection")
            verdict = self.call("packet", *identity)
            self.assertEqual(verdict["profile"], profiles[1])
            self.assertEqual(verdict["context"]["model"], judge["model"])

    def test_own_usage_survives_replay_and_missing_workers_remain_unknown(self) -> None:
        from factory.processes import improvement_usage
        from factory.processes.records import Attempt

        self.evidence("original", "primary")
        run = self.call("init", "--request", "cost-report")["run_id"]
        bound, packet = self.bind(run)
        report = {
            "dispatch": packet["dispatch"],
            "variant": packet["variant"],
            "mode": packet["mode"],
            "summary": "Read the selected source",
            "observations": [],
        }
        command = [
            "report",
            *bound,
            "--request",
            "finish",
            "--report",
            self.json_file("retro.json", report),
            "--reviewed-run",
            "original",
        ]
        row = {
            "session": "observed-worker",
            "request": "p1",
            "tokens": 7,
            "cost": {"amount": 0.01, "currency": "USD"},
        }
        with self.assertRaisesRegex(ValueError, "bound session"):
            self.call(
                *command,
                "--usage-file",
                self.json_file("wrong.json", [row | {"session": "foreign"}]),
            )
        args = [*command, "--usage-file", self.json_file("usage.json", [row, row])]
        self.assertEqual(self.call(*args), self.call(*args))
        actual = self.call("status", "--run", run)["usage"]["cycle"]
        self.assertEqual(
            actual,
            {
                "tokens": 7,
                "measured_dispatches": 1,
                "total_dispatches": 1,
                "token_observations": 1,
                "token_coverage": {"total_tokens": {"observed": 7, "observations": 1}},
                "costs": {"USD": {"amount": 0.01, "observations": 1, "measured_dispatches": 1}},
            },
        )
        record = current_database().processes.get(self.root, run)
        second, third = [
            Attempt(role="judge", node="judge", dispatch=t, number=i, handle=t, status="done")
            for i, t in enumerate(["second", "third"], 1)
        ]
        record.state.attempts["judge"] = [second, third]
        other = improvement_usage.Measurement(session="second", request="p1", tokens=13)
        improvement_usage.receive(second, [other, other])
        total = improvement_usage.report(record)["cycle"]
        self.assertEqual(
            (total["tokens"], total["measured_dispatches"], total["total_dispatches"]), (20, 2, 3)
        )
        for attempts in record.state.attempts.values():
            for attempt in attempts:
                attempt.evidence.clear()
        self.assertEqual(
            improvement_usage.report(record)["cycle"],
            {
                "tokens": None,
                "measured_dispatches": 0,
                "total_dispatches": 3,
                "token_observations": 0,
                "token_coverage": {},
                "costs": {},
            },
        )

    def test_partial_usage_on_both_retro_inputs_and_the_judge_packet(self) -> None:
        from dataclasses import replace

        from factory.runtime.observability.acpx_usage import Attempt, Session, Usage
        from factory.runtime.observability.export_feed import RunObservation
        from tests.factory.runtime.workflow_fixture import WorkflowFixture

        fixture = WorkflowFixture(self.addCleanup)
        source = fixture.init()["run_id"]
        scoped = ["--source-workspace", str(fixture.root), "--source-run", source]

        def session(ticket: str, tokens: int) -> Session:
            return Session(
                name=ticket,
                connection="test",
                cwd=str(fixture.root),
                usage_basis="opencode-acp-usage-v1",
                attempts=[
                    Attempt(
                        node_id="verify",
                        dispatch_id=ticket,
                        agent="tester",
                        role="tester",
                        transport="acp",
                    )
                ],
                request_token_usage={
                    "request": Usage(input_tokens=tokens, output_tokens=0, total_tokens=tokens)
                },
            )

        partial = RunObservation(
            source,
            "unit-fixture",
            "active",
            None,
            [],
            [],
            {"a", "b", "c", "d"},
            [],
            [session("a", 7), session("a", 7), session("b", 13)],
            [],
            [],
            {},
        )
        foreign = replace(partial, run="foreign", sessions=[session("foreign", 2000)])
        for index, (record, expected) in enumerate(
            [
                (partial, (20, 2, 4)),
                (replace(partial, current_dispatches={"a", "b", "c"}), (20, 2, 3)),
                (replace(partial, current_dispatches={"a", "b", "c"}, sessions=[]), (None, 0, 3)),
                (replace(partial, current_dispatches=set()), (20, 2, None)),
            ]
        ):
            with (
                self.subTest(expected=expected),
                patch(
                    "factory.database.sqlite.sqlite_export_feed.read_run",
                    return_value=[foreign, record],
                ),
            ):
                for standalone in (True, False):
                    opened = self.call(
                        "init",
                        "--request",
                        f"usage-{index}-{standalone}",
                        *scoped,
                        standalone=standalone,
                    )
                    bound, packet = self.bind(opened["run_id"], standalone=standalone)
                    material = packet["sources"][0]
                    usage = material["facts"]["usage"]
                    self.assertEqual(
                        (usage["tokens"], usage["measured_dispatches"], usage["total_dispatches"]),
                        expected,
                    )
                    if expected[2] is None:
                        self.assertTrue(any("Total dispatch count" in g for g in material["gaps"]))
                    obs = {
                        "source_id": source,
                        "episode": f"measure-{index}",
                        "process": "implement",
                        "operation": "measure",
                        "condition": "test",
                        "symptom": "missing coverage",
                        "evidence": material["evidence"][0],
                        "rationale": "Selected primary input",
                        "outcome": "failure",
                    }
                    self.submit(bound, packet, [], [obs], standalone=standalone)
                    if not standalone:
                        judge = self.call("claim", "--run", opened["run_id"], "--request", "judge")
                        ident = [
                            "--run",
                            opened["run_id"],
                            "--dispatch",
                            judge["dispatch"],
                            "--handle",
                            "independent-judge",
                        ]
                        self.call("bind", *ident, "--request", "bound-judge")
                        primary = self.call("packet", *ident)["sources"][0]
                        self.assertEqual(primary["facts"]["usage"], usage)

    def test_native_current_stop_resolution_and_cancelled_archive(self) -> None:
        from factory.processes.improvement_intake import census
        from tests.factory.runtime.workflow_fixture import WorkflowFixture

        fixture = WorkflowFixture(self.addCleanup)
        state = fixture.init()
        db = current_database()
        source = fixture.root.resolve()
        project = state["config"]["_project"]["data"]["id"]

        def read() -> Overview:
            return census(self.root, source, project, project, db)

        self.assertEqual(read().events, [])
        state["escalation_stops"] = {
            "label": {
                "reason": "Choose a new base?",
                "decision": "human",
                "node_id": "develop",
                "kind": "requirements",
                "cause": "review",
                "budget_exhausted": False,
            }
        }
        node = next(iter(state["nodes"]))
        state["escalation_stops"]["label"]["node_id"] = node
        fixture.ledger.save(state, "correction_decided", node=node, decision="human")
        waiting = read()
        self.assertEqual([q.question for q in waiting.questions], ["Choose a new base?"])
        self.assertEqual([e.kind for e in waiting.events], ["correction_decided"])
        del state["escalation_stops"]["label"]
        fixture.ledger.save(state, "task_resumed", task="label", evidence="Owner accepted base")
        self.assertEqual(read().questions, [])
        fixture.ledger.archive("cancelled", "Owner cancelled")
        closed = read()
        self.assertEqual(
            [e.kind for e in closed.events], ["correction_decided", "task_resumed", "archived"]
        )
        self.assertEqual(len({e.run_id for e in closed.events}), 1)
        self.assertEqual(db.history.census(source, "another-variant").events, [])

    def test_time_window_only_on_first_successful_listing(self) -> None:
        day = 86400
        stamps = [(0, 0), (1, 4 * day), (2, 10 * day), (3, 10 * day)]
        events = [
            SourceEvent(run_id=str(i), sequence=i, at=at, kind="archived", reference="ref" + str(i))
            for i, at in stamps
        ]
        queue = select(Overview(events=events), [], 10 * day)
        self.assertEqual([e.run_id for e in queue.events], ["1", "2", "3"])
        prior = [
            {
                "ignored": queue.ignored,
                "accepted": ["ref1"],
                "enumerated": True,
                "arrivals": ["ref2", "ref3"],
            }
        ]
        late = SourceEvent(run_id="4", sequence=4, at=1, kind="incident", reference="late")
        for gap in (1, 3, 10):
            q = select(Overview(events=[*events, late]), prior, (10 + gap) * day)
            self.assertEqual([e.run_id for e in q.events], ["2", "3", "4"])

    def test_missing_checkout_remains_missing_on_init_and_status(self) -> None:
        missing = self.root / "never-created"
        cycle = self.cli("init", "--request", "missing", "--source-workspace", str(missing))
        self.assertEqual((cycle["outcome"], cycle["role"]), ("incomplete", None))
        self.assertIn(str(missing), cycle["gaps"]["source-workspace"])
        self.assertFalse(missing.exists())
        self.assertIn("source-workspace", self.cli("status", "--run", cycle["run_id"])["gaps"])
        self.assertFalse(missing.exists())
        missing.mkdir()
        current = self.cli("init", "--request", "now-exists", "--source-workspace", str(missing))
        self.assertEqual(current["outcome"], "no-new-events")

    def test_new_supplement_is_reviewed_while_previous_reference_is_missing(self) -> None:
        first = self.evidence("affected", "first")
        file = self.root / "first.md"
        original = file.read_bytes()
        file.unlink()
        for request in ("loss", "still-lost"):
            self.assertEqual(self.cli("init", "--request", request)["outcome"], "incomplete")
        second = self.evidence("affected", "second")
        partial = self.cli("init", "--request", "partly-readable")
        self.assertEqual(partial["selected"], ["affected"])
        bound, packet = self.bind(partial["run_id"])
        material = packet["sources"][0]
        self.assertTrue(any("first.md" in gap for gap in material["gaps"]))
        self.assertEqual([x.split("#")[0] for x in material["evidence"]], ["second.md"])
        result = self.submit(bound, packet, ["affected"])
        self.assertEqual(result["accepted"], ["evidence:" + second])
        self.assertEqual(result["remaining"], 1)
        self.assertEqual(self.cli("init", "--request", "no-new-access")["role"], None)
        file.write_bytes(original)
        recovered = self.cli("init", "--request", "restored")
        self.assertEqual(recovered["selected"], ["affected"])
        result = self.submit(*self.bind(recovered["run_id"]), ["affected"])
        self.assertEqual(result["accepted"], ["evidence:" + first])
        self.assertEqual(self.cli("init", "--request", "complete")["outcome"], "no-new-events")

    def test_native_supplement_order_and_partial_native_archive(self) -> None:
        from factory.project.profile_io import load_profile
        from tests.factory.runtime.workflow_fixture import WorkflowFixture

        fixture = WorkflowFixture(self.addCleanup)
        fixture.fixture_profile.write_text("id: " + self.project["id"] + "\n", encoding="utf-8")
        fixture.config["_project"] = load_profile(fixture.fixture_profile)
        fixture.config["_files"].update(fixture.config["_project"]["files"])
        source = ["--source-workspace", str(fixture.root)]
        self.assertEqual(
            self.call("init", "--request", "first", *source)["outcome"], "no-new-events"
        )
        native = fixture.init()["run_id"]
        fixture.ledger.archive("cancelled", "Fixture cancelled")
        for run, name, process in [
            ("separate", "later", "session"),
            (native, "extra", "implement"),
        ]:
            (fixture.root / (name + ".md")).write_text("Primary text.", encoding="utf-8")
            self.call(
                "evidence",
                *source,
                "--request",
                name,
                "--payload",
                self.json_file(
                    name + ".json",
                    dict(
                        run_id=run,
                        process=process,
                        file=name + ".md",
                        kind="incident",
                        description="Evidence",
                    ),
                ),
            )
        with patch(
            "factory.database.sqlite.sqlite_history_repository.archived_state",
            side_effect=OSError("archive unavailable"),
        ):
            partial = self.call("init", "--request", "partial-native", *source)
            self.assertEqual(partial["selected"], [native, "separate"])
            self.assertIn("archive unavailable", partial["gaps"][native])
            bound, packet = self.bind(partial["run_id"])
            primary = packet["sources"][0]
            self.assertEqual([ref.split("#")[0] for ref in primary["evidence"]], ["extra.md"])
            self.assertTrue(any("archive unavailable" in gap for gap in primary["gaps"]))
            result = self.submit(bound, packet, partial["selected"])
            self.assertTrue(all(ref.startswith("evidence:") for ref in result["accepted"]))
            self.assertEqual(
                self.call("init", "--request", "still-blocked", *source)["selected"], []
            )
        recovered = self.call("init", "--request", "restored-native", *source)
        self.assertEqual(recovered["selected"], [native])
        accepted = self.submit(*self.bind(recovered["run_id"]), [native])["accepted"]
        self.assertTrue(accepted and all(ref.startswith(native + "/events/") for ref in accepted))
        self.assertEqual(
            self.call("init", "--request", "consumed", *source)["outcome"], "no-new-events"
        )
