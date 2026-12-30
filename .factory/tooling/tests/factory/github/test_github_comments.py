"""Offline tests for the GitHub-specific adaptation of source note helpers."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from typing import Literal
from unittest.mock import patch

import pytest

from factory.cli import main as cli_main
from factory.github.fetch_note import fetch_comments, find_context, main, validate_comments
from factory.github.fetch_recent_notes import recent
from tests import CLI


class CommentsTest(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_pagination_retains_late_reply(self) -> None:
        pages = [[{"id": 1}], [{"id": 2, "in_reply_to_id": 1}]]
        with patch(
            "factory.github.fetch_note.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(pages), ""),
        ) as run:
            comments = fetch_comments("review", 8, "owner/repo")
        command = run.call_args.args[0]
        self.assertIn("--paginate", command)
        self.assertIn("--slurp", command)
        self.assertIn("repos/owner/repo/pulls/8/comments?per_page=100", command)
        self.assertEqual([note["id"] for note in find_context(comments, 2, "review")[1]], [1, 2])

    @pytest.mark.level("unit")
    def test_issue_namespace_never_fetches_review(self) -> None:
        with patch(
            "factory.github.fetch_note.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, '[[{"id": 1}]]', ""),
        ) as run:
            fetch_comments("issue", 8)
        self.assertEqual(run.call_count, 1)
        self.assertIn("repos/{owner}/{repo}/issues/8/comments?per_page=100", run.call_args.args[0])

    @pytest.mark.level("unit")
    def test_issue_same_id_does_not_join_thread(self) -> None:
        comments = [{"id": 1}, {"id": 2, "in_reply_to_id": 1}]
        self.assertEqual(find_context(comments, 2, "issue")[1], [comments[1]])

    @pytest.mark.level("unit")
    def test_missing_comment_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "not found"):
            find_context([{"id": 1}], 9, "review")

    @pytest.mark.level("unit")
    def test_incomplete_thread_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "incomplete"):
            find_context([{"id": 2, "in_reply_to_id": 1}], 2, "review")

    @pytest.mark.level("unit")
    def test_cycle_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "cyclic"):
            find_context(
                [{"id": 1, "in_reply_to_id": 2}, {"id": 2, "in_reply_to_id": 1}], 1, "review"
            )

    @pytest.mark.level("unit")
    def test_complete_thread_preserves_full_body_and_position(self) -> None:
        comments = [
            {
                "id": 1,
                "body": "x" * 1000,
                "path": "a.dart",
                "line": None,
                "original_line": 4,
                "commit_id": "abc",
                "side": "RIGHT",
            },
            {"id": 2, "in_reply_to_id": 1},
            {"id": 3},
        ]
        out = io.StringIO()
        with (
            patch("sys.argv", ["fetch_note.py", "review", "2"]),
            patch("sys.stdin", io.StringIO(json.dumps(comments))),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(main(), 0)
        self.assertIn("x" * 1000, out.getvalue())
        self.assertIn(">>> #2", out.getvalue())
        self.assertIn("side=RIGHT commit=abc", out.getvalue())
        self.assertNotIn("#3", out.getvalue())

    @pytest.mark.level("integration")
    def test_note_json_reads_pipe_and_preserves_comment_thread(self) -> None:
        root = {"id": 1, "body": "First\nSecond", "path": "a.dart", "line": None}
        reply = {"id": 2, "in_reply_to_id": 1, "body": "Ответ"}
        result = subprocess.run(
            [*CLI, "pr", "note", "review", "2", "--json"],
            input=json.dumps([reply, root, {"id": 3}]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            {"kind": "review", "target": reply, "thread_root": 1, "thread": [root, reply]},
            json.loads(result.stdout),
        )

    @pytest.mark.level("unit")
    def test_recent_notes_json_preserves_newest_order_and_empty_collection(self) -> None:
        latest = {"id": 2, "created_at": "2026-11-24", "body": "Latest"}
        for comments, expected in (([{"id": 1}, latest], [latest]), ([], [])):
            with (
                self.subTest(comments=comments),
                patch("factory.github.fetch_recent_notes.fetch_comments", return_value=comments),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(
                    0, cli_main(["pr", "recent-notes", "issue", "8", "-n", "1", "--json"])
                )
                self.assertEqual(
                    {"kind": "issue", "pr": 8, "comments": expected}, json.loads(output.getvalue())
                )

    @pytest.mark.level("unit")
    def test_api_failure_does_not_claim_not_found_or_fallback(self) -> None:
        with patch(
            "factory.github.fetch_note.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 1, "", "permission denied\nAuthorization: secret-canary"
            ),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "permission denied") as failure:
                fetch_comments("review", 8)
        self.assertNotIn("secret-canary", str(failure.exception))
        self.assertEqual(run.call_count, 1)

    @pytest.mark.level("unit")
    def test_invalid_page_fails(self) -> None:
        with patch(
            "factory.github.fetch_note.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, '{"message": "error"}', ""),
        ):
            with self.assertRaisesRegex(ValueError, "paginated"):
                fetch_comments("review", 8)

    @pytest.mark.level("unit")
    def test_invalid_comment_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, r"id: .*integer"):
            find_context([{"id": "1"}], 1, "issue")

    @pytest.mark.level("unit")
    def test_recent_orders_before_limit(self) -> None:
        comments = [
            {"id": 1, "created_at": "2026-02"},
            {"id": 3, "created_at": "2026-01"},
            {"id": 2, "created_at": "2026-02"},
        ]
        self.assertEqual([note["id"] for note in recent(validate_comments(comments), 2)], [2, 1])

    @pytest.mark.level("unit")
    def test_recent_rejects_negative(self) -> None:
        with self.assertRaises(ValueError):
            recent([], -1)

    @pytest.mark.level("unit")
    def test_zero_pr_is_not_pipe_mode(self) -> None:
        with (
            patch("sys.argv", ["fetch_note.py", "review", "1", "0"]),
            patch("sys.stdin") as stdin,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 2)
        stdin.read.assert_not_called()

    @pytest.mark.level("unit")
    def test_repo_cannot_inject_endpoint(self) -> None:
        with patch("factory.github.fetch_note.subprocess.run") as run:
            with self.assertRaises(ValueError):
                fetch_comments("review", 8, "owner/repo/../bad")
        run.assert_not_called()

    @pytest.mark.level("unit")
    def test_injected_transport_preserves_thread_semantics(self) -> None:
        from factory.github.fetch_note import (
            fetch_comments,
            find_context,
        )

        calls = []

        def run(
            command: list[str],
            *,
            capture_output: Literal[True],
            text: Literal[True],
            check: Literal[False],
        ) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output)
            self.assertTrue(text)
            self.assertFalse(check)
            calls.append(command)
            pages = [[{"id": 1, "body": "root"}], [{"id": 2, "in_reply_to_id": 1, "body": "reply"}]]
            return subprocess.CompletedProcess(command, 0, json.dumps(pages), "")

        comments = fetch_comments("review", 12, "owner/repo", run=run)
        target, thread = find_context(comments, 2, "review")
        self.assertEqual(2, target["id"])
        self.assertEqual([1, 2], [note["id"] for note in thread])
        self.assertEqual(1, len(calls))
        self.assertIn("repos/owner/repo/pulls/12/comments?per_page=100", calls[0])

    @pytest.mark.level("unit")
    def test_comment_formatting_is_pure(self) -> None:
        from factory.github.fetch_note import render_note

        text = render_note({"id": 2, "body": "review", "user": {"login": "author"}}, 2)
        self.assertTrue(text.startswith(">>> #2 author"))
        self.assertIn("review", text)


if __name__ == "__main__":
    unittest.main()
