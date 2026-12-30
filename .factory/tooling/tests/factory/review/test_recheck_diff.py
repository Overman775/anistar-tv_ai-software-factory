"""Exercise repeat Review deltas from pinned local candidate bytes."""

import base64
import tempfile
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pytest

from factory.review import local_snapshot
from factory.review.local_snapshot import capture
from factory.review.path_policy import PathPolicy, Patterns
from factory.review.protocol.diff import parse_diff
from factory.review.protocol.shapes import ImprovementStart, LocalSnapshot
from factory.review.recheck_diff import candidate_delta, permitted_snapshot
from factory.runtime.workflow_core import Invalid, graph_identity
from tests.factory.review.cycle_fixture import ReviewCycleFixture


def pin_diff(snapshot: LocalSnapshot, raw: bytes) -> None:
    snapshot["diff_base64"] = base64.b64encode(raw).decode("ascii")
    snapshot["diff_sha256"] = sha256(raw).hexdigest()
    snapshot["id"] = graph_identity(
        {
            key: value
            for key, value in snapshot.items()
            if key not in {"id", "diff_base64", "observed", "entire_checkout"}
        }
    )


class CandidateDeltaTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name, "checkout").resolve()
        self.consumer = "lib/second consumer.dart"
        path = self.root / self.consumer
        path.parent.mkdir(parents=True)
        path.write_bytes(b"second consumer before\n")
        self.case = ReviewCycleFixture(self.root, baseline_paths=[self.consumer])

    def snapshot(self, scope: list[str] | None = None) -> LocalSnapshot:
        return capture(self.root, base=self.case.base_sha, scope=scope)

    def child_snapshot(
        self, start: ImprovementStart, policy: PathPolicy | None = None
    ) -> LocalSnapshot:
        return local_snapshot.capture_filtered(
            self.root,
            head=self.case.base_sha,
            base=self.case.base_sha,
            scope=list(start["files"]),
            policy=policy or PathPolicy(Patterns(), Patterns(secret_patterns=("private.txt",))),
            improvement_start=start,
        )

    @pytest.mark.level("integration")
    def test_child_uses_saved_edits_absence_and_modes_through_recheck(self) -> None:
        case = self.case
        secret = self.root / "private.txt"
        secret.write_bytes(b"withheld old\n")
        start = case.improvement_start([*case.scope, self.consumer, secret.name])
        with self.assertRaisesRegex(Invalid, "no change"):
            self.child_snapshot(start)
        edited = self.root / case.edited_path
        edited.write_bytes(b"Approved label\nfirst edit\n")
        (self.root / case.deleted_path).write_bytes(b"legacy receipt\n")
        secret.write_bytes(b"withheld new\n")
        first = self.child_snapshot(start)
        patch = base64.b64decode(first["diff_base64"])
        self.assertIn(b" Approved label\n+first edit\n", patch)
        self.assertIn(b"+legacy receipt\n", patch)
        self.assertIsNone(first["files"][case.deleted_path]["old"])
        self.assertNotIn(b"withheld", patch)
        self.assertNotIn(case.added_path, first["files"])
        self.assertNotEqual(first["id"], self.snapshot(case.scope)["id"])
        edited.write_bytes(b"Approved label\nsecond edit\n")
        (self.root / case.added_path).chmod(0o755)
        second = self.child_snapshot(start)
        mode_change = second["files"][case.added_path]["new"]
        assert mode_change is not None
        self.assertEqual(mode_change["mode"], "100755")
        self.assertFalse(local_snapshot.matches_checkout(first, self.root))
        previous = permitted_snapshot(first, lambda p: p != secret.name)
        current = permitted_snapshot(second, lambda p: p != secret.name)
        assert previous is not None and current is not None
        self.assertNotIn(secret.name, previous["improvement_start"]["files"])
        delta = candidate_delta(self.root, previous, current)
        assert delta is not None
        self.assertEqual(delta["scope_files"], sorted([case.edited_path, case.added_path]))
        self.assertIn("-first edit\n+second edit", delta["diff"])
        self.assertNotIn("legacy receipt", delta["diff"])
        other = deepcopy(current)
        other["improvement_start"]["source_sha256"] = "1" * 64
        pin_diff(other, base64.b64decode(other["diff_base64"]))
        self.assertIsNone(candidate_delta(self.root, previous, other))

    @pytest.mark.level("integration")
    def test_child_deletion_does_not_rename_to_its_backup_or_an_outside_copy(self) -> None:
        name = self.case.added_path
        file = self.root / name
        start = self.case.improvement_start([name])
        file.unlink()
        for duplicate in (False, True):
            if duplicate:
                (self.root / "notes.txt").write_bytes(b"return history\n")
            local = self.child_snapshot(start)
            self.assertEqual(list(local["files"]), [name])
            self.assertEqual([row["kind"] for row in local["selection"]], ["delete"])
            self.assertIn(b"-return history", base64.b64decode(local["diff_base64"]))

    @pytest.mark.level("integration")
    def test_child_holds_a_possible_secret_transfer_across_its_scope(self) -> None:
        name = self.case.added_path
        start = self.case.improvement_start([name])
        (self.root / name).rename(self.root / "private.txt")
        result = self.child_snapshot(start)
        self.assertIn("selection_error", result)
        self.assertEqual(result["selection"][0]["role"], "excluded")
        self.assertEqual(result["diff_base64"], "")
        self.assertEqual(list(result["observed"]), [name])

    @pytest.mark.level("integration")
    def test_changes_outside_scope_can_withhold_a_second_move_and_invalidate_review(self) -> None:
        source = self.case.edited_path
        first, second = "private.txt", "new.txt"
        policy = PathPolicy(Patterns(), Patterns(secret_patterns=(first, self.consumer)))
        start = self.case.improvement_start([source, first, second])
        (self.root / source).unlink()
        (self.root / first).write_bytes(b"first never shown\n")
        (self.root / second).write_bytes(b"second initially visible\n")
        before = self.child_snapshot(start, policy)
        self.assertIn("selection_error", before)
        self.assertIn(b"+second initially visible", base64.b64decode(before["diff_base64"]))
        (self.root / "unrelated.txt").write_bytes(b"new public file\n")
        local_snapshot.check_visibility(self.root, before, policy)
        self.assertEqual(self.child_snapshot(start, policy)["id"], before["id"])
        (self.root / self.consumer).unlink()
        with self.assertRaisesRegex(Invalid, "visibility changed"):
            local_snapshot.check_visibility(self.root, before, policy)
        after = self.child_snapshot(start, policy)
        self.assertEqual(before["files"], after["files"])
        self.assertNotEqual(before["id"], after["id"])
        self.assertEqual(after["diff_base64"], "")
        self.case._git("restore", "--", self.consumer)
        with self.assertRaisesRegex(Invalid, "visibility changed"):
            local_snapshot.check_visibility(self.root, after, policy)
        self.assertEqual(self.child_snapshot(start, policy)["id"], before["id"])

    @pytest.mark.level("integration")
    def test_child_cannot_use_git_when_its_saved_input_is_missing_or_changed(self) -> None:
        name = self.case.edited_path
        start = self.case.improvement_start([name])
        (self.root / name).write_bytes(b"before\n")
        local = self.child_snapshot(start)
        material = start["files"][name]
        assert material is not None
        store = self.root / ".factory/memory/self-improvement/parent-fixture/blobs"
        blob = store / material["sha256"]
        blob.write_bytes(b"before\n")
        with self.assertRaisesRegex(Invalid, "input changed"):
            self.child_snapshot(start)
        blob.unlink()
        with self.assertRaisesRegex(Invalid, "Missing self-improvement"):
            self.child_snapshot(start)
        public = permitted_snapshot(local, lambda _: True)
        assert public is not None
        self.assertIsNone(candidate_delta(self.root, public, public))

    @pytest.mark.level("integration")
    def test_last_read_to_latest_includes_both_repairs_and_second_consumer(self) -> None:
        case = self.case
        first_only = b"first review\x00"
        (self.root / case.added_path).write_bytes(first_only)
        (self.root / "lib/unchanged.dart").write_bytes(b"same changed content\n")
        first = self.snapshot()

        (self.root / case.edited_path).write_bytes(b"repair reported blocker\n")
        (self.root / case.added_path).unlink()
        (self.root / case.deleted_path).write_bytes(b"legacy receipt\n")
        self.snapshot()  # S2 failed its checks before Reviewer read it.

        test = "lib/regression_test.dart"
        (self.root / test).write_bytes(b"repair failing test\n")
        (self.root / self.consumer).write_bytes(b"second consumer after\n")
        third = self.snapshot()
        index = self.root / ".git/index"
        index_before = index.read_bytes()
        delta = candidate_delta(self.root, first, third)
        assert delta is not None

        expected = sorted(
            [case.edited_path, case.added_path, case.deleted_path, test, self.consumer]
        )
        self.assertEqual(delta["scope_files"], expected)
        self.assertEqual(sorted(delta["candidate_files"]), expected)
        self.assertEqual(delta["from_snapshot"], first["id"])
        self.assertEqual(delta["to_snapshot"], third["id"])
        patch = base64.b64decode(delta["diff_base64"], validate=True)
        self.assertEqual(sha256(patch).hexdigest(), delta["diff_sha256"])
        self.assertEqual(patch.decode(), delta["diff"])
        self.assertEqual(parse_diff(delta["diff"])["binary"], {case.added_path})
        self.assertIn(b"-Approved label\n+repair reported blocker\n", patch)
        self.assertIn(b"+repair failing test\n", patch)
        self.assertIn(b"-second consumer before\n+second consumer after\n", patch)
        self.assertIn(b"+legacy receipt\n", patch)
        self.assertNotIn(b"same changed content", patch)
        self.assertEqual(
            delta["candidate_files"][case.added_path],
            {"old": {"mode": "100644", "sha256": sha256(first_only).hexdigest()}, "new": None},
        )
        self.assertIsNone(delta["candidate_files"][case.deleted_path]["old"])
        self.assertEqual(candidate_delta(self.root, first, third), delta)
        self.assertEqual(index.read_bytes(), index_before)
        self.assertEqual(self.snapshot(), third)

    @pytest.mark.level("integration")
    def test_identical_candidate_bytes_produce_empty_delta(self) -> None:
        before = self.snapshot()
        self.case._git("add", "--all")
        self.case._git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=.git/unused-hooks",
            "commit",
            "-qm",
            "Same candidate bytes at a new HEAD",
        )
        after = self.snapshot()
        self.assertNotEqual(before["id"], after["id"])
        delta = candidate_delta(self.root, before, after)
        assert delta is not None
        self.assertEqual(delta["scope_files"], [])
        self.assertEqual(delta["candidate_files"], {})
        self.assertEqual(delta["diff"], "")
        self.assertEqual(delta["diff_base64"], "")
        self.assertEqual(delta["diff_sha256"], sha256(b"").hexdigest())

    @pytest.mark.level("integration")
    def test_corrupt_saved_snapshot_falls_back(self) -> None:
        before = self.snapshot()
        self.case.change_bytes()
        after = self.snapshot()
        malformed = deepcopy(before)
        malformed["diff_base64"] = "not Base64"
        with self.subTest("malformed patch"):
            self.assertIsNone(candidate_delta(self.root, malformed, after))
        raw = base64.b64decode(before["diff_base64"], validate=True)
        malformed["diff_base64"] = base64.b64encode(raw + b"extra").decode("ascii")
        with self.subTest("wrong raw patch digest"):
            self.assertIsNone(candidate_delta(self.root, malformed, after))
        with self.subTest("valid patch contradicts pinned candidate bytes"):
            pin_diff(malformed, raw.replace(b"+Approved label\n", b"+Changed label\n"))
            self.assertIsNone(candidate_delta(self.root, malformed, after))
        with self.subTest("patch paths differ from pinned scope"):
            pin_diff(malformed, raw.replace(b"lib/example.dart", b"lib/foreign.dart"))
            self.assertIsNone(candidate_delta(self.root, malformed, after))
        with self.subTest("current candidate data also checked"):
            self.assertIsNone(candidate_delta(self.root, before, malformed))

    @pytest.mark.level("integration")
    def test_incompatible_workspace_scope_or_base_falls_back(self) -> None:
        before = self.snapshot()
        self.case.change_bytes()
        after = self.snapshot()
        with self.subTest("wrong workspace"):
            self.assertIsNone(candidate_delta(self.root.parent, before, after))
        with self.subTest("different explicit scopes"):
            self.assertIsNone(
                candidate_delta(
                    self.root,
                    self.snapshot([self.case.edited_path]),
                    self.snapshot([self.case.edited_path, self.case.added_path]),
                )
            )
        with self.subTest("different scope mode"):
            self.assertIsNone(candidate_delta(self.root, before, self.snapshot(self.case.scope)))
        with self.subTest("different base"):
            other_base = deepcopy(after)
            other_base["base_sha"] = "1" * 40
            pin_diff(other_base, base64.b64decode(after["diff_base64"], validate=True))
            self.assertIsNone(candidate_delta(self.root, before, other_base))
