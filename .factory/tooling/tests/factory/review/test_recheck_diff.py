"""Exercise repeat Review deltas from pinned local candidate bytes."""

import base64
import tempfile
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from factory.review.local_snapshot import capture
from factory.review.protocol.diff import parse_diff
from factory.review.protocol.shapes import LocalSnapshot
from factory.review.recheck_diff import candidate_delta
from factory.runtime.workflow_core import graph_identity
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
