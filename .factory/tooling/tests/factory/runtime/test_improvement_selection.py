"""Exercise independent routing, a deferred finding and owner-authorized Capture."""

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import pytest

from factory.database.provider import current_database
from factory.processes import improvement_run, improvement_selection
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from tests.fixture_bundle import ROOT as FIXTURE_ROOT


@pytest.mark.level("integration")
class SelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = FIXTURE_ROOT / "factory.yaml"
        policy = load_config(self.config)["_project"]["data"]
        self.variant = policy["id"]
        (self.root / "AGENTS.md").write_text("Controlled selection fixture.")
        for doc in policy["documents"].values():
            path = self.root / doc["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Check declared evidence.")
        (self.root / "case.md").write_text("Primary incident and legitimate control.")

    def call(
        self,
        *args: str,
        payload: dict[str, Any] | None = None,
        report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        argv = ["--workspace", str(self.root), "--config", str(self.config), *args]
        for option, value in (("--payload", payload), ("--report", report)):
            if value is not None:
                path = self.root / "transport.json"
                path.write_text(json.dumps(value))
                argv.extend((option, str(path)))
        return improvement_run.operate(
            improvement_run.build_parser(argparse.ArgumentParser()).parse_args(argv)
        )

    def bind(self, run: str, role: str) -> tuple[list[str], dict[str, Any]]:
        t = self.call("claim", "--run", run, "--request", role)
        args = ["--run", run, "--dispatch", t["dispatch"], "--handle", role + "-worker"]
        self.call("bind", *args, "--request", "bind-" + role)
        return args, self.call("packet", *args)

    def judge(self, routes: list[str], *extra: str) -> tuple[str, list[str], list[dict[str, Any]]]:
        run = self.call(
            "init",
            "--request",
            "one",
            "--source-file",
            "case.md",
            "--allow-path",
            "candidate.txt",
            *extra,
        )["run_id"]
        bound, packet = self.bind(run, "retro")
        src = packet["sources"][0]
        self.call(
            "report",
            *bound,
            "--request",
            "retro-result",
            report={
                "dispatch": packet["dispatch"],
                "variant": packet["variant"],
                "mode": "record",
                "summary": "Retro recommendation marker",
                "observations": [
                    dict(
                        source_id=src["source_id"],
                        episode=f"episode-{i}",
                        process=src["process"],
                        evidence=src["evidence"][0],
                        operation=f"op-{i}",
                        condition="normal",
                        symptom=f"loss-{i}",
                        rationale="Author recommendation marker",
                        outcome="failure",
                    )
                    for i in range(len(routes))
                ],
            },
        )
        bound, packet = self.bind(run, "judge")
        self.assertNotIn("recommendation marker", json.dumps(packet))
        initial = [
            dict(
                finding_id=f["finding"]["finding_id"],
                revision=f["finding"]["revision"],
                evidence=f["observations"][0]["evidence"],
                safeguard="Current check misses this case",
                keep_reason="Maybe isolated",
                cheapest_check="Compare current command with incident",
                route=r,
                reason="Primary result",
                advice_already_visible=False,
            )
            for r, f in zip(routes, packet["findings"], strict=True)
        ]
        self.call("preselect", *bound, "--request", "own", payload={"choices": initial})
        self.assertIn("Retro recommendation marker", json.dumps(self.call("packet", *bound)))
        return (
            run,
            bound,
            [
                {"finding_id": c["finding_id"], "route": c["route"], "reason": "Observed evidence"}
                for c in initial
            ],
        )

    def test_replacement_judge_makes_its_own_blind_choice(self) -> None:
        run, bound, choices = self.judge(["skipped"])
        prior = self.call("packet", *bound)["preselection"]
        self.call("stopped", *bound, "--request", "stopped", "--evidence", "Worker exited")
        new = self.call("claim", "--run", run, "--request", "replacement")["dispatch"]
        args = ["--run", run, "--dispatch", new]
        with self.assertRaisesRegex(Invalid, "fresh"):
            self.call("bind", *args, "--handle", "judge-worker", "--request", "old-session")
        args += ["--handle", "new-judge"]
        self.call("bind", *args, "--request", "replacement-bind")
        packet = self.call("packet", *args)
        self.assertNotIn("retro_report", packet)
        first = [
            {k: v for k, v in c.items() if k != "observations"} for c in prior["choices"].values()
        ]
        self.call("preselect", *args, "--request", "replacement-choice", payload={"choices": first})
        result = self.call(
            "report", *args, "--request", "replacement-final", payload={"choices": choices}
        )
        self.assertIsNone(result["selected"])
        history = self.call("history", "--run", run)["history"]
        self.assertEqual(sum(row["event"] == "preselect" for row in history), 2)

    def test_cancel_releases_only_this_runs_reserved_finding(self) -> None:
        run, bound, choices = self.judge(["selected"])
        choices[0].update(problem="Loss", success="Restored", control="Neighbor passes")
        self.call("report", *bound, "--request", "final", payload={"choices": choices})
        self.call(
            "child",
            "--run",
            run,
            "--request",
            "prepare",
            payload={
                "action": "prepare",
                "files": ["candidate.txt"],
                "case_check": "case",
                "control_check": "control",
                "verification": "command",
            },
        )
        args = ["cancel", "--run", run, "--request", "cancel", "--evidence", "Owner stopped work"]
        self.assertEqual(self.call(*args), self.call(*args))
        registry = current_database().retro
        finding = choices[0]["finding_id"]
        history = registry.show(self.root, self.variant, finding)
        assert history is not None
        self.assertEqual(history.attempts[0].status, "failed")
        self.assertEqual(
            registry.reserve_attempt(self.root, self.variant, finding, "later").run_id, "later"
        )

    def test_one_execution_and_next_ready_finding(self) -> None:
        run, bound, choices = self.judge(["selected", "deferred-limit"])
        choices[0].update(
            problem="Loss", success="No repeat", control="Legitimate retry still runs"
        )
        with self.assertRaisesRegex(Invalid, "At most one"):
            self.call(
                "report",
                *bound,
                "--request",
                "bad",
                payload={"choices": [choices[0], {**choices[1], "route": "selected"}]},
            )
        result = self.call("report", *bound, "--request", "final", payload={"choices": choices})
        self.assertEqual(
            result, self.call("report", *bound, "--request", "final", payload={"choices": choices})
        )
        self.assertEqual(self.call("status", "--run", run)["action"], "child")
        self.assertEqual(
            improvement_selection.ready(self.root, self.variant), [choices[1]["finding_id"]]
        )
        self.assertEqual(
            improvement_selection.eligible(
                self.root, self.variant, [c["finding_id"] for c in choices]
            ),
            [],
        )
        second = self.call("init", "--request", "two", "--allow-path", "candidate.txt")
        self.assertEqual(second["action"], "judge")

    def test_targeted_mixed_selection_shows_current_question_to_the_owner(self) -> None:
        from factory.runtime import teacher

        run, bound, choices = self.judge(["selected", "lesson"])
        choices[0].update(problem="Loss", success="No repeat", control="Legitimate retry")
        choices[1]["lesson_action"] = "Verify the original check"
        cmd = ("report", *bound, "--request", "final")
        ballot = {"choices": choices}
        first = self.call(*cmd, payload=ballot)
        [q] = first["questions"]
        self.assertEqual(choices[1]["finding_id"], q["finding_id"])
        self.assertEqual("Передать Teacher?", q["question"])
        self.assertEqual(choices[0]["finding_id"], first["selected"]["finding_id"])
        self.assertEqual([q], self.call("status", "--run", run)["questions"])
        self.assertEqual([], teacher.pending(self.root))
        improvement_selection.reply_lesson(
            self.root, self.variant, q["finding_id"], q["key"], False
        )
        self.assertEqual([], self.call("status", "--run", run)["questions"])
        self.assertEqual([], self.call(*cmd, payload=ballot)["questions"])

    def test_owner_answer_key_and_redelivery(self) -> None:
        _, bound, choices = self.judge(["lesson"])
        choices[0]["lesson_action"] = "Repeat the demonstrated check"
        self.call("report", *bound, "--request", "final", payload={"choices": choices})
        [q] = improvement_selection.questions(self.root, self.variant)
        reply = improvement_selection.reply_lesson
        with self.assertRaisesRegex(Invalid, "closed"):
            reply(self.root, self.variant, q["finding_id"], "previous", True)
        first = reply(self.root, self.variant, q["finding_id"], q["key"], True)
        self.assertEqual(first, reply(self.root, self.variant, q["finding_id"], q["key"], True))
        self.assertEqual(improvement_selection.questions(self.root, self.variant), [])
        self.assertEqual(
            current_database().teacher.read(self.root, first["teacher_event"]).operation, "capture"
        )

    def test_delegated_capture_or_skip_terminates(self) -> None:
        run, bound, choices = self.judge(["lesson", "skipped"], "--allow-capture")
        choices[0]["lesson_action"] = "Compare documented primary records"
        result = self.call("report", *bound, "--request", "final", payload={"choices": choices})
        self.assertTrue(result["teacher_event"])
        self.assertEqual(self.call("status", "--run", run)["terminal"], "completed")
        self.assertEqual(improvement_selection.questions(self.root, self.variant), [])

    def test_judge_reads_the_resolved_base_after_a_branch_moves(self) -> None:
        from factory.processes import improvement_patch

        def git(*words: str) -> str:
            return improvement_patch.git(self.root, *words).decode().strip()

        git("init", "-b", "review")
        git("config", "user.email", "fixture@example.test")
        git("config", "user.name", "Fixture")
        git("add", "case.md")
        git("commit", "-m", "Pinned")
        base = git("rev-parse", "HEAD")
        _, bound, _ = self.judge(["skipped"], "--target-branch", "review")
        git("commit", "--allow-empty", "-m", "Moved")
        packet = self.call("packet", *bound)
        self.assertEqual(packet["comparison"], {"repository": str(self.root), "revision": base})
        self.assertNotEqual(git("rev-parse", "HEAD"), base)

    def test_completed_lesson_returns_the_original_capture_reason(self) -> None:
        from factory.runtime import teacher

        run, bound, choices = self.judge(["lesson"])
        choices[0]["lesson_action"] = "Repeat the demonstrated check"
        self.call("report", *bound, "--request", "final", payload={"choices": choices})
        [q] = improvement_selection.questions(self.root, self.variant)
        first = improvement_selection.reply_lesson(
            self.root, self.variant, q["finding_id"], q["key"], True
        )
        event = first["teacher_event"]
        self.assertEqual(
            self.call("status", "--run", run)["teacher_results"][0]["status"], "pending"
        )
        teacher.complete(self.root, event, reason="Existing card already includes the action")
        [result] = self.call("status", "--run", run)["teacher_results"]
        self.assertEqual(
            (result["event_id"], result["status"], result["reason"], result["lessons"]),
            (event, "completed", "Existing card already includes the action", []),
        )
        self.assertEqual(
            first,
            improvement_selection.reply_lesson(
                self.root, self.variant, q["finding_id"], q["key"], True
            ),
        )

    def test_scoped_capture_wait_is_visible_only_for_its_source(self) -> None:
        from factory.runtime import teacher

        source = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (source / "case.md").write_text("Confirmed scoped source episode.")
        args = ["--source-workspace", str(source)]
        run, bound, choices = self.judge(["lesson"], "--allow-capture", *args)
        choices[0]["lesson_action"] = "Review the original receipt"
        delegated = self.call("report", *bound, "--request", "final", payload={"choices": choices})
        key = delegated["teacher_event"]
        question = "Can this case be retained?"
        teacher.park(self.root, key, question)
        [capture] = self.call("status", "--run", run)["teacher_results"]
        assert capture["event_id"] == key
        general = self.call("init", "--request", "same", *args)
        [wait] = general["questions"]
        self.assertEqual(
            (wait["run_id"], wait["teacher_event"], wait["question"], wait["key"]),
            (run, key, question, capture["question_key"]),
        )
        self.assertEqual(self.call("init", "--request", "other")["questions"], [])
        self.assertEqual(
            self.call("init", "--request", "other-variant", "--variant", "control", *args)[
                "questions"
            ],
            [],
        )
        moved = self.root / "unavailable"
        source.rename(moved)
        try:
            self.assertEqual(self.call("status", "--run", general["run_id"])["questions"], [wait])
        finally:
            moved.rename(source)
        teacher.reply(self.root, key, wait["key"], "owner note", "Keep the scoped lesson")
        self.assertEqual(self.call("status", "--run", general["run_id"])["questions"], [])

    def test_general_intake_and_reminders_require_the_same_source_checkout(self) -> None:
        original_source = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (original_source / "case.md").write_text("A confirmed source incident.", encoding="utf-8")
        source = ["--source-workspace", str(original_source)]
        _, bound, choices = self.judge(["selected", "deferred-limit", "lesson"], *source)
        choices[0].update(problem="Loss", success="No repeat", control="Legitimate retry")
        choices[2]["lesson_action"] = "Verify the original check"
        self.call("report", *bound, "--request", "select", payload={"choices": choices})
        other = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        empty = self.call("init", "--request", "other", "--source-workspace", str(other))
        self.assertEqual(
            (empty["outcome"], empty["role"], empty["questions"]), ("no-new-events", None, [])
        )
        self.assertEqual(self.call("status", "--run", empty["run_id"])["questions"], [])
        original = self.call("init", "--request", "same", "--allow-path", "candidate.txt", *source)
        self.assertEqual(original["finding_ids"], [choices[1]["finding_id"]])
        self.assertEqual(original["role"], "judge")
        self.assertEqual(
            [q["finding_id"] for q in original["questions"]], [choices[2]["finding_id"]]
        )
        # The permanent controller still knows its own scoped lesson proposal during a source outage.
        moved = self.root / "temporarily-unavailable"
        original_source.rename(moved)
        try:
            snapshot = self.call("status", "--run", original["run_id"])
            self.assertIn("source-workspace", snapshot["gaps"])
            self.assertEqual(
                [q["finding_id"] for q in snapshot["questions"]], [choices[2]["finding_id"]]
            )
            self.assertFalse(original_source.exists())
        finally:
            moved.rename(original_source)
