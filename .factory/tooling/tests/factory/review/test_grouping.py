"""Exercise grouped Review with a real Git patch and persisted progress."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml

from factory.processes import engine
from factory.processes.records import ProcessRun, ProcessState
from factory.review import (
    cycle_runtime,
    group_actions,
    group_diff,
    group_reading,
    grouping,
    grouping_owner,
)
from factory.review.grouping_records import Group, Operation, Side
from factory.runtime.contracts import ReviewGrouping
from factory.runtime.workflow_config import review_grouping
from factory.runtime.workflow_core import Invalid

LIMITS: ReviewGrouping = {"max_changed_lines": 3000, "max_files_per_group": 10}


def run_at(snapshot: str) -> ProcessRun:
    return ProcessRun(
        run_id=snapshot,
        process="code-review",
        subject={},
        definitions={},
        handlers={},
        revision=0,
        state=ProcessState(phase="review"),
    )


def feature(
    path: str, lines: int = 0, role: Literal["main", "test", "excluded"] = "main"
) -> Operation:
    return {
        "id": path,
        "role": role,
        "kind": "feature",
        "old": None,
        "new": path,
        "additions": lines,
        "deletions": 0,
    }


def group(operations: list[int], question: str = "Check changed behavior.") -> dict[str, Any]:
    return {
        "operations": operations,
        "question": question,
        "expected_evidence": "Cite the effect on the consumer.",
    }


def finish(
    run: ProcessRun,
    assignment: Group,
    evidence: list[str],
    *,
    attempt: str = "main-attempt",
    status: str = "complete",
    inspected: list[int] | None = None,
) -> dict[str, Any]:
    return dict(
        grouping.accept_result(
            run,
            assignment["id"],
            attempt,
            {
                "snapshot_id": grouping.state(run)["snapshot_id"],
                "group_id": assignment["id"],
                "attempt": attempt,
                "status": status,
                "reason": "Reviewed the behavior and potential issue.",
                "evidence": evidence,
                "inspected": inspected or [],
            },
        )
    )


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


class ThresholdTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_threshold_equality_and_primary_roles(self) -> None:
        for lines, expected in ((2999, False), (3000, False), (3001, True)):
            with self.subTest(lines=lines):
                run = run_at("candidate")
                value = grouping.prepare(run, [feature("main.py", lines)], LIMITS, run.run_id)
                self.assertEqual(value["required"], expected)
        for files, expected in ((9, False), (10, False), (11, True)):
            with self.subTest(files=files):
                run = run_at("candidate")
                value = grouping.prepare(
                    run, [feature(f"{i}.bin") for i in range(files)], LIMITS, run.run_id
                )
                self.assertEqual(value["required"], expected)
        ops = [feature("tests/helper.py", 9000, "test"), feature("closed", 9000, "excluded")]
        mixed = grouping.prepare(run_at("mixed"), [feature("main.py", 400), *ops], LIMITS, "mixed")
        self.assertFalse(mixed["required"])
        self.assertEqual(mixed["changed_lines"], 400)
        self.assertEqual(mixed["primary_count"], 1)
        self.assertEqual(len(mixed["operations"]), 2)
        tests = grouping.prepare(run_at("tests"), ops, LIMITS, "tests")
        self.assertTrue(tests["required"])
        self.assertEqual(tests["changed_lines"], 9000)

    @pytest.mark.level("integration")
    def test_installed_strict_config_and_pinned_values(self) -> None:
        factory_root = Path(__file__).resolve().parents[4]
        settings = yaml.safe_load((factory_root / "factory.yaml").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "factory.yaml"
            for filename in ("factory.yaml", "factory.example.yaml"):
                self.assertEqual(review_grouping(factory_root / filename), LIMITS)
            settings["review"].pop("grouping")
            path.write_text(yaml.safe_dump(settings), encoding="utf-8")
            self.assertEqual(review_grouping(path), LIMITS)
            pinned = run_at("candidate")
            ops = [feature("main.py", 3001)]
            self.assertTrue(
                grouping.prepare(pinned, ops, review_grouping(path), "candidate")["required"]
            )
            custom = {"max_changed_lines": 4000, "max_files_per_group": 2}
            settings["review"]["grouping"] = custom
            path.write_text(yaml.safe_dump(settings), encoding="utf-8")
            self.assertEqual(review_grouping(path), custom)
            self.assertTrue(
                grouping.prepare(pinned, ops, review_grouping(path), "candidate")["required"]
            )
            self.assertFalse(
                grouping.prepare(run_at("fresh"), ops, review_grouping(path), "fresh")["required"]
            )
            for field in LIMITS:
                for invalid in (0, "100", True):
                    with self.subTest(field=field, invalid=invalid):
                        settings["review"]["grouping"] = {**custom, field: invalid}
                        path.write_text(yaml.safe_dump(settings), encoding="utf-8")
                        with self.assertRaises(Invalid):
                            review_grouping(path)

    @pytest.mark.level("unit")
    def test_invalid_layout_keeps_issuance_closed(self) -> None:
        run = run_at("candidate")
        grouping.prepare(run, [feature("large.py", 3001)], LIMITS, run.run_id)
        for operation, ranges in (
            (2, []),
            (1, [{"side": "new", "start": 2, "end": 3001}]),
            (
                1,
                [
                    {"side": "new", "start": 1, "end": 50},
                    {"side": "new", "start": 50, "end": 3001},
                ],
            ),
        ):
            with self.subTest(operation=operation, ranges=ranges):
                with self.assertRaises(Invalid):
                    grouping.accept_layout(
                        run, {"groups": [{**group([operation]), "ranges": {"1": ranges}}]}
                    )
                self.assertEqual(
                    grouping.closure_errors(run), ["Review group layout is outstanding"]
                )
                self.assertIsNone(grouping.status(run))
        ranges = [
            {"side": "new", "start": 1, "end": 50},
            {"side": "new", "start": 51, "end": 3001},
        ]
        normalized = grouping.accept_layout(
            run, {"groups": [{**group([1]), "ranges": {"1": ranges}}]}
        )
        self.assertEqual(normalized[0]["ranges"]["1"], ranges)


class ReadingTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_split_rename_remains_one_operation_with_both_sides(self) -> None:
        run = run_at("rename")
        operation: Operation = {
            "id": "rename",
            "role": "main",
            "kind": "rename",
            "old": "before.py",
            "new": "after.py",
            "additions": 1,
            "deletions": 1,
        }
        diff = (
            "diff --git a/after.py b/after.py\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/after.py\n@@ -0,0 +1 @@\n+print(2)\n"
            "diff --git a/before.py b/before.py\ndeleted file mode 100644\n"
            "--- a/before.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-print(1)\n"
        )
        saved = grouping.prepare(run, [operation], LIMITS, run.run_id, diff=diff)
        self.assertEqual(saved["primary_count"], 1)
        self.assertEqual(
            saved["ranges"]["1"],
            [{"side": side, "start": 1, "end": 1} for side in ("old", "new")],
        )
        page = group_diff.read_diff(run, "main", 1, diff)
        self.assertEqual(
            [(item["path"], item["ranges"]) for item in page["sides"]],
            [
                ("before.py", [{"side": "old", "start": 1, "end": 1}]),
                ("after.py", [{"side": "new", "start": 1, "end": 1}]),
            ],
        )

    @pytest.mark.level("unit")
    def test_source_continuation_and_context_test_on_same_snapshot(self) -> None:
        run = run_at("candidate")
        test = {
            "id": "test",
            "role": "test",
            "kind": "delete",
            "old": "context_test.py",
            "new": None,
            "additions": 0,
            "deletions": 600,
        }
        old = "".join(
            f"old check {'required' if number == 580 else number}\n" for number in range(1, 601)
        )
        diff = (
            "diff --git a/context_test.py b/context_test.py\n"
            "deleted file mode 100644\n--- a/context_test.py\n+++ /dev/null\n@@ -1,600 +0,0 @@\n"
            + "".join("-" + line for line in old.splitlines(keepends=True))
        )
        grouping.prepare(run, [feature("main.py", 1), test], LIMITS, run.run_id, diff=diff)
        packet = grouping.state(run)
        self.assertFalse(packet["required"])

        def source(path: str, side: Side) -> str:
            self.assertEqual((path, side), ("context_test.py", "old"))
            return old

        first = group_reading.read_file(run, "main", 2, "old", read_source=source)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["ranges"], [{"side": "old", "start": 1, "end": 500}])
        self.assertEqual(first["next_start"], 501)
        question = {
            "snapshot_id": "candidate",
            "group_id": "main",
            "question_id": "refund",
            "question": "Does the old test protect the invariant?",
            "required_ranges": [{"operation": 2, "side": "old", "start": 580, "end": 580}],
        }
        grouping.record_checkpoint(
            run,
            "main",
            {
                **question,
                "outcome": "open",
                "reason": "Need the remaining test lines.",
                "evidence": [first["receipt"]],
                "next_check": "Continue from line 501.",
            },
        )
        self.assertEqual(grouping.closure_errors(run), ["Review question refund is outstanding"])
        attempt = {
            **question,
            "outcome": "established",
            "reason": "Cited check.",
            "evidence": [
                first["receipt"],
            ],
        }
        with self.assertRaisesRegex(Invalid, "needs its source range"):
            grouping.record_checkpoint(run, "main", attempt)
        resumed = ProcessRun.model_validate_json(run.model_dump_json())
        rest = group_reading.read_file(
            resumed, "main", 2, "old", read_source=source, start=first["next_start"]
        )
        self.assertFalse(rest["truncated"])
        self.assertIn("old check required", rest["text"])
        self.assertEqual(rest["ranges"], [{"side": "old", "start": 501, "end": 600}])
        grouping.record_checkpoint(resumed, "main", {**attempt, "evidence": [rest["receipt"]]})
        self.assertEqual(grouping.closure_errors(resumed), [])
        patch = group_diff.read_diff(resumed, "main", 2, diff)
        self.assertEqual(patch["position_unit"], "diff_lines")
        self.assertTrue(patch["truncated"])
        self.assertEqual(patch["sides"][0]["ranges"], [{"side": "old", "start": 1, "end": 495}])
        tail = group_diff.read_diff(resumed, "main", 2, diff, start=patch["next_start"])
        self.assertIn("-old check required", tail["text"])
        self.assertFalse(tail["truncated"])


class GroupActionTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_bound_helper_retry_and_duplicate_delivery(self) -> None:
        run = run_at("candidate")
        manifest = {"snapshot_id": "candidate"}
        grouping.prepare(
            run,
            [feature("a.bin"), feature("b.bin")],
            {"max_changed_lines": 3000, "max_files_per_group": 1},
            run.run_id,
        )
        engine.claim(run, engine.Offer(group_actions.MAIN, "reviewer"))
        main = run.state.attempts[group_actions.MAIN][-1]
        main.handle, main.status = "main-session", "running"
        parser = argparse.ArgumentParser()
        parser.add_argument("action", choices=group_actions.ACTIONS)
        parser.add_argument("--id")
        parser.add_argument("--dispatch")
        parser.add_argument("--handle")
        group_actions.add_arguments(parser)

        def apply(args: argparse.Namespace, value: dict[str, Any]) -> dict[str, Any]:
            return group_actions.apply(
                run, manifest, args, value, source=lambda path, side: "", targets=lambda side: []
            )

        apply(
            parser.parse_args(
                [
                    "group-layout",
                    "--id",
                    main.node,
                    "--dispatch",
                    main.dispatch,
                    "--handle",
                    main.handle,
                ]
            ),
            {"groups": [group([1]), group([2])]},
        )
        node = group_actions.node("group-1")
        offer = group_actions.offered(run, node)
        assert offer is not None
        engine.claim(run, offer)
        lost = run.state.attempts[node][-1]
        lost.handle, lost.status = "lost-session", "unknown"
        self.assertEqual(engine.claim(run, offer)["action"], "reconcile")
        lost.status = "failed"
        engine.claim(run, offer)
        helper = run.state.attempts[node][-1]
        old = group_actions.packet(run, lost, {})
        issued = group_actions.packet(run, helper, {})
        self.assertIsNone(cycle_runtime.reserved_worker(run, node, old))
        self.assertIs(cycle_runtime.reserved_worker(run, node, issued), helper)
        helper.handle, helper.status = "helper-session", "running"
        self.assertIsNone(cycle_runtime.reserved_worker(run, node, issued))
        ticket = ["--id", node, "--dispatch", helper.dispatch, "--handle", helper.handle]
        with self.assertRaisesRegex(Invalid, "cannot read a different group"):
            apply(
                parser.parse_args(["group-read", *ticket, "--group", "group-2", "--side", "new"]),
                {},
            )
        self.assertEqual(
            group_actions.read_packet(run, parser.parse_args(["group-packet", *ticket]), {})[
                "attempt"
            ],
            helper.dispatch,
        )
        result = {
            "snapshot_id": run.run_id,
            "group_id": "group-1",
            "attempt": helper.dispatch,
            "status": "complete",
            "reason": "Compared the binary operation's metadata.",
            "evidence": [],
            "inspected": [1],
        }
        args = parser.parse_args(["group-submit", *ticket])
        self.assertEqual(apply(args, result), result)
        self.assertEqual(helper.status, "done")
        run.state = ProcessRun.model_validate_json(run.model_dump_json()).state
        self.assertEqual(apply(args, result), result)
        progress = grouping.status(run)
        assert progress is not None
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["pending"], ["group-2"])


class OwnerQuestionTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_access_observation_and_risk_have_distinct_effects(self) -> None:
        for kind in ("access", "observation", "risk_accepted"):
            with self.subTest(kind=kind):
                self.exercise_owner_answer(kind)

    def exercise_owner_answer(self, kind: str) -> None:
        run = run_at("candidate")
        grouping.prepare(
            run,
            [feature("payments.py", 1), feature("retry.py")],
            {"max_changed_lines": 3000, "max_files_per_group": 1},
            "candidate",
        )
        grouping.accept_layout(run, {"groups": [group([1]), group([2])]})
        read = group_reading.read_file(
            run,
            "main",
            1,
            "new",
            read_source=lambda path, side: "send_payment_with_unique_key()\n",
        )
        checkpoint = {
            "snapshot_id": "candidate",
            "group_id": "main",
            "question_id": "provider-retry",
            "question": "Does the provider charge twice after a timeout?",
            "outcome": "open",
            "reason": "The local code cannot show the provider's retry behavior.",
            "evidence": [read["receipt"]],
            "next_check": "Observe a timeout and retry in the provider's sandbox.",
        }
        grouping.record_checkpoint(run, "main", checkpoint)
        basis = {
            "snapshot_id": "candidate",
            "criterion_id": "unique-charge",
            "scenario": "Timeout after upstream accepted the payment",
        }
        value = {
            **basis,
            "question_id": "provider-retry",
            "need": "access",
            "question": "Can you grant access to the provider's sandbox?",
            "attempted_checks": [
                {
                    "action": "Inspect request and retry setup.",
                    "result": "The service reuses its key; provider behavior is unavailable locally.",
                    "evidence": [read["receipt"]],
                }
            ],
            "missing": "Actual timeout and retry observation",
            "recommendation": "Grant sandbox access and repeat the same request once.",
        }

        def ask() -> dict[str, Any]:
            saved = grouping.state(run)
            return dict(
                grouping_owner.request(
                    run,
                    value,
                    snapshot=saved["snapshot_id"],
                    checkpoints=saved["checkpoints"],
                    criteria={"unique-charge"},
                    evidence=set(saved["reads"]),
                )
            )

        addressed = ask()
        self.assertEqual(ask(), addressed)
        rows = grouping_owner.status(run, grouping.state(run)["checkpoints"])
        self.assertEqual([item["state"] for item in rows], ["awaiting_owner"])
        self.assertEqual(grouping.pending(run), ["group-1", "group-2"])
        finish(run, grouping.assignment(run, "group-2"), [], inspected=[2])
        self.assertEqual(grouping.pending(run), ["group-1"])
        wrong = {**basis, "kind": kind, "answer": "Owner's answer", "actor": "owner"}
        with self.assertRaises(Invalid):
            grouping_owner.answer(run, addressed["id"], {**wrong, "scenario": "different"})
        answered = grouping_owner.answer(run, addressed["id"], wrong)
        self.assertEqual(grouping_owner.answer(run, addressed["id"], wrong), answered)
        self.assertEqual(len(grouping_owner.continuation(run)[0]["answers"]), 1)
        still_open = grouping_owner.blocking(run, grouping.state(run)["checkpoints"])
        self.assertEqual([item["state"] for item in still_open], [kind])
        final = {key: item for key, item in checkpoint.items() if key != "next_check"}
        final.update(
            outcome="refuted",
            reason="Reviewed the observation for that exact retry.",
            evidence=[
                answered["receipt"],
            ],
        )
        if kind == "observation":
            resumed = ProcessRun.model_validate_json(run.model_dump_json())
            grouping.record_checkpoint(resumed, "main", final)
            self.assertEqual(
                grouping_owner.blocking(resumed, grouping.state(resumed)["checkpoints"]), []
            )
        else:
            with self.assertRaises(Invalid):
                grouping.record_checkpoint(run, "main", final)
            self.assertIn(
                "Review question provider-retry is outstanding", grouping.closure_errors(run)
            )


class LargeGitReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        git(self.root, "init", "--quiet", "--template=")
        git(self.root, "config", "user.email", "review@example.com")
        git(self.root, "config", "user.name", "Review Fixture")
        sizes = {"api.py": 2600, "first.py": 800, "second.py": 800, "third.py": 800}
        self.before: dict[str, str] = {}
        self.after: dict[str, str] = {}
        self.ops: list[Operation] = []
        for name, size in sizes.items():
            self.before[name] = "".join(f'old_{number} = "{name}"\n' for number in range(size))
            self.after[name] = "".join(f'new_{number} = "{name}"\n' for number in range(size))
            if name == "api.py":
                self.before[name] = (
                    "def oldContract(): pass\n" + self.before[name].split("\n", 1)[1]
                )
                self.after[name] = "def newContract(): pass\n" + self.after[name].split("\n", 1)[1]
            (self.root / name).write_text(self.before[name], encoding="utf-8")
            self.ops.append(
                {
                    "id": name,
                    "role": "main",
                    "kind": "modify",
                    "old": name,
                    "new": name,
                    "additions": size,
                    "deletions": size,
                }
            )
        self.before["untouched.py"] = self.after["untouched.py"] = (
            "from api import oldContract\noldContract()\noldContract()\n"
        )
        (self.root / "untouched.py").write_text(self.before["untouched.py"], encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "--quiet", "-m", "baseline")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        for name, content in self.after.items():
            (self.root / name).write_text(content, encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "--quiet", "-m", "refactor")
        self.head = git(self.root, "rev-parse", "HEAD").strip()
        self.diff = git(self.root, "diff", "--no-ext-diff", "--no-color", self.base, self.head)
        self.proposal = {
            "groups": [
                {
                    **group([1]),
                    "risk": {
                        "first_step": "Inspect the API definition and callers.",
                        "distinguishing_observation": "A surviving caller still invokes the old symbol.",
                    },
                },
                group([1, 2], "Check the first use site and the API contract."),
                group([3]),
            ],
            "seams": [
                {
                    "id": "consumer",
                    "question": "Does a consumer still call the old contract?",
                    "groups": [1, 2],
                    "operation_dependencies": [1, 2],
                    "consumer_query": "oldContract(",
                }
            ],
        }

    def read_source(self, name: str, side: Side) -> str:
        return git(self.root, "show", f"{self.base if side == 'old' else self.head}:{name}")

    def allowed(self, side: Side) -> list[str]:
        return git(
            self.root, "ls-tree", "-r", "--name-only", self.base if side == "old" else self.head
        ).splitlines()

    def prepare(self, label: str = "refactor") -> ProcessRun:
        run = run_at(label)
        saved = grouping.prepare(run, self.ops, LIMITS, label, diff=self.diff)
        self.assertEqual(saved["changed_lines"], 10000)
        return run

    def assess_groups(
        self, run: ProcessRun, groups: list[Group], distributed: bool
    ) -> set[tuple[str, int, int]]:
        coverage: set[tuple[str, int, int]] = set()
        for index, assignment in enumerate(groups, 1):
            evidences = []
            group_id = assignment["id"]
            reader = group_id if distributed else "main"
            attempt = f"helper-{index}" if distributed else "main"
            for operation in assignment["operations"]:
                start = 1
                while True:
                    page = group_diff.read_diff(run, reader, operation, self.diff, start=start)
                    for record in page["sides"]:
                        evidences.append(record["receipt"])
                        for span in record["ranges"]:
                            coverage.update(
                                (span["side"], operation, number)
                                for number in range(span["start"], span["end"] + 1)
                            )
                    if page["next_start"] is None:
                        break
                    if start == 1 and index == 1:
                        finish(run, assignment, evidences, attempt=attempt, status="partial")
                        status = grouping.status(run)
                        assert status is not None
                        self.assertEqual(status["completed"], 0)
                        resumed = ProcessRun.model_validate_json(run.model_dump_json())
                        run.state = resumed.state
                    start = page["next_start"]
            result = finish(run, assignment, evidences, attempt=attempt)
            grouping.accept_result(run, group_id, attempt, result)
            status = grouping.status(run)
            assert status is not None
            self.assertEqual(status["completed"], index)
            self.assertNotIn("potential issue", json.dumps(status))
        return coverage

    @pytest.mark.level("integration")
    def test_same_git_scope_sequential_and_distributed(self) -> None:
        coverage = []
        for distributed in (False, True):
            with self.subTest(distributed=distributed):
                run = self.prepare()
                groups = grouping.accept_layout(run, self.proposal)
                self.assertEqual([item["operations"] for item in groups], [[1], [2], [3], [4]])
                self.assertEqual(groups[1]["context"], [1])
                self.assertIsNone(groups[3]["risk"])
                self.assertEqual(grouping.accept_layout(run, self.proposal), groups)
                package = {
                    "calls": 3,
                    "matches": [
                        {"path": name, "side": "new", "text_sha256": name} for name in self.after
                    ],
                    "texts": self.after,
                }
                helper = grouping.ticket(run, "group-2", "helper-attempt", package)
                self.assertEqual({op["new"] for op in helper["operations"]}, {"api.py", "first.py"})
                self.assertEqual(set(helper["rule_package"]["texts"]), {"api.py", "first.py"})
                self.assertEqual(helper["rule_package"]["calls"], 3)
                self.assertEqual(grouping.ticket(run, "group-2", "helper-attempt", package), helper)
                coverage.append(self.assess_groups(run, groups, distributed))
                self.close_consumer_seam(run)
        self.assertEqual(coverage[0], coverage[1])
        self.assertEqual(len(coverage[0]), 10000)

    def close_consumer_seam(self, run: ProcessRun) -> None:
        self.assertEqual(grouping.closure_errors(run), ["Review seam consumer is outstanding"])

        def search(scope: Literal["group", "allowed"], limit: int = 100) -> dict[str, Any]:
            return group_reading.search(
                run,
                "group-1" if scope == "group" else "main",
                "oldContract(",
                "new",
                scope,
                read_source=self.read_source,
                allowed_targets=self.allowed,
                limit=limit,
            )

        group_result = search("group")
        self.assertEqual((group_result["matches"], group_result["status"]), (0, "complete"))
        truncated = search("allowed", 1)
        self.assertEqual(truncated["status"], "truncated")
        self.assertEqual((truncated["partial_path"], truncated["next_line"]), ("untouched.py", 3))
        checkpoint = {
            "snapshot_id": run.run_id,
            "group_id": "main",
            "question_id": "consumer",
            "question": self.proposal["seams"][0]["question"],
            "outcome": "established",
            "reason": "An unchanged consumer calls a removed symbol.",
        }
        for result in (group_result, truncated):
            with self.assertRaises(Invalid):
                grouping.record_checkpoint(
                    run,
                    "main",
                    {
                        **checkpoint,
                        "evidence": [
                            result["receipt"],
                        ],
                    },
                )
        found = search("allowed")
        self.assertEqual(found["status"], "complete")
        self.assertEqual({row["path"] for row in found["results"]}, {"untouched.py"})
        grouping.record_checkpoint(run, "main", {**checkpoint, "evidence": [found["receipt"]]})
        self.assertEqual(grouping.closure_errors(run), [])

    @pytest.mark.level("integration")
    def test_recheck_reopens_local_and_cross_group_assignments(self) -> None:
        previous = self.prepare()
        groups = grouping.accept_layout(previous, self.proposal)
        self.assess_groups(previous, groups, False)
        self.close_consumer_seam(previous)
        read = group_reading.read_file(
            previous, "main", 1, "new", read_source=self.read_source, limit=1
        )
        grouping.record_checkpoint(
            previous,
            "main",
            {
                "snapshot_id": previous.run_id,
                "group_id": "main",
                "question_id": "signature",
                "question": "Did the function signature retain its arguments?",
                "outcome": "refuted",
                "reason": "The definition currently takes no arguments.",
                "evidence": [read["receipt"]],
            },
        )
        keys = {op["id"] for op in self.ops}
        for name, expected in (("third.py", ["group-4"]), ("api.py", ["group-1", "group-2"])):
            with self.subTest(name=name):
                current = self.prepare("new-candidate")
                self.assertTrue(
                    grouping.recheck_layout(
                        current,
                        previous,
                        same_policy=True,
                        equivalent_operations=keys - {name},
                    )
                )
                self.assertEqual(grouping.pending(current), expected)
                status = grouping.status(current)
                assert status is not None
                self.assertEqual((status["completed"], status["total"]), (0, len(expected)))
                reopened = grouping.state(current)["checkpoints"]
                if name == "api.py":
                    self.assertEqual(reopened["signature"]["outcome"], "open")
                    self.assertEqual(reopened["signature"]["evidence"], [])
                else:
                    self.assertEqual(reopened, {})
                self.assertEqual(grouping.state(current)["reads"], {})
        fallback = self.prepare("changed-policy")
        self.assertFalse(
            grouping.recheck_layout(
                fallback,
                previous,
                same_policy=False,
                equivalent_operations=keys - {"third.py"},
            )
        )
        self.assertIn("Review group layout is outstanding", grouping.closure_errors(fallback))

    def commit_repair(self, label: str, replacements: dict[str, tuple[str, str]]) -> ProcessRun:
        for name, (before, after) in replacements.items():
            file = self.root / name
            source = file.read_text(encoding="utf-8")
            self.assertIn(before, source)
            file.write_text(source.replace(before, after, 1), encoding="utf-8")
        git(self.root, "add", "--", *replacements)
        git(self.root, "commit", "--quiet", "-m", label)
        self.head = git(self.root, "rev-parse", "HEAD").strip()
        self.diff = git(self.root, "diff", "--no-ext-diff", "--no-color", self.base, self.head)
        return self.prepare(self.head)

    @pytest.mark.level("integration")
    def test_second_repair_reopens_changes_outside_the_previous_subset(self) -> None:
        original = self.prepare(self.head)
        groups = grouping.accept_layout(original, self.proposal)
        self.assess_groups(original, groups, False)
        self.close_consumer_seam(original)
        keys = {item["id"] for item in self.ops}

        first = self.commit_repair("local repair", {"third.py": ("new_0", "local_0")})
        self.assertTrue(
            grouping.recheck_layout(
                first,
                original,
                same_policy=True,
                equivalent_operations=keys - {"third.py"},
            )
        )
        self.assertEqual(grouping.pending(first), ["group-4"])
        self.assess_groups(first, [grouping.assignment(first, "group-4")], False)
        self.assertEqual(grouping.closure_errors(first), [])
        first = ProcessRun.model_validate_json(first.model_dump_json())

        second = self.commit_repair(
            "local and shared repair",
            {
                "third.py": ("local_0", "local_1"),
                "api.py": ("def newContract(): pass", "def newContract(): return None"),
            },
        )
        equivalent = keys - {"api.py", "third.py"}
        self.assertTrue(
            grouping.recheck_layout(
                second,
                first,
                same_policy=True,
                equivalent_operations=equivalent,
            )
        )
        self.assertEqual(grouping.pending(second), ["group-1", "group-2", "group-4"])
        progress = grouping.status(second)
        assert progress is not None
        self.assertEqual(progress["open_seams"], ["consumer"])
        groups = [grouping.assignment(second, item) for item in grouping.pending(second)]
        for assignment in groups:
            with self.assertRaisesRegex(Invalid, "missing inspected evidence"):
                finish(second, assignment, [])
        coverage = self.assess_groups(second, groups, False)
        self.assertEqual({number for _side, number, _line in coverage}, {1, 2, 4})
        self.close_consumer_seam(second)
        self.assertEqual(grouping.closure_errors(second), [])

        legacy = ProcessRun.model_validate_json(first.model_dump_json())
        grouping.state(legacy).pop("catalog")
        fallback = self.prepare(self.head)
        self.assertFalse(
            grouping.recheck_layout(
                fallback,
                legacy,
                same_policy=True,
                equivalent_operations=equivalent,
            )
        )
        self.assertEqual(grouping.pending(fallback), [])
        self.assertEqual(grouping.closure_errors(fallback), ["Review group layout is outstanding"])
        self.assertIn(
            "complete group and seam catalog",
            grouping.reading_catalog(fallback)["recheck_fallback"],
        )

        # A later snapshot with unchanged permitted operations must not fabricate a subset.
        unchanged = self.prepare("same-permitted-bytes")
        self.assertFalse(
            grouping.recheck_layout(
                unchanged,
                second,
                same_policy=True,
                equivalent_operations=keys,
            )
        )
        self.assertEqual(grouping.pending(unchanged), [])
        self.assertEqual(grouping.closure_errors(unchanged), ["Review group layout is outstanding"])
