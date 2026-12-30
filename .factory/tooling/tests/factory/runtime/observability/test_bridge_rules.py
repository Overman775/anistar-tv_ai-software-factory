"""Data-only telemetry parsing rules."""

import json
import unittest
from unittest.mock import patch

import pytest

from factory.runtime.observability.acp_tools import summarize_tools
from factory.runtime.observability.otlp_bridge import retry_after_seconds


class BridgeRuleTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_retry_after_date_and_malformed_hint(self) -> None:
        with patch("factory.runtime.observability.otlp_bridge.time.time", return_value=10):
            self.assertEqual(retry_after_seconds("Thu, 01 Jan 1970 00:00:30 GMT"), 20)
            self.assertEqual(retry_after_seconds("Thu, 01 Jan 1970 00:00:01 GMT"), 0)
        self.assertIsNone(retry_after_seconds("invalid"))
        self.assertEqual(retry_after_seconds("12"), 12)

    @pytest.mark.level("unit")
    def test_partial_tool_output_recovers_after_an_oversized_or_invalid_line(self) -> None:
        update = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "x",
            "status": "failed",
            "kind": "private-kind",
        }
        good = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": "s", "update": update},
            }
        ).encode()
        summary = summarize_tools([b"x" * (1024 * 1024), b"xxx\n{broken}\n" + good[:10], good[10:]])
        self.assertTrue(summary.partial)
        self.assertEqual(summary.counts, {("unknown", "failed"): 1})
        self.assertNotIn("private-kind", str(summary))
        clean = summarize_tools([good.replace(b"private-kind", b"read")])
        self.assertFalse(clean.partial)
        self.assertEqual(clean.counts, {("read", "failed"): 1})
