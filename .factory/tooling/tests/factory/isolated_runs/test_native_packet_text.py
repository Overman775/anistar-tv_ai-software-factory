"""Packet text survives both Native MCP adapters within the reader limit."""

import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from factory.isolated_runs import linux_supervisor, macos_worker
from factory.runtime.packets.content import PACKET_RESPONSE_LIMIT, packet_chunks, packet_response


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("body", "expected_bytes"),
    [("Я" * 2750, None), ("🌲" * 1375, None), ("R" * 5500, 5728), ('"' * 5500, 11228)],
)
def test_native_packet_text_preserves_result(body: str, expected_bytes: int | None) -> None:
    (chunk,) = packet_chunks(body.encode())
    value = {
        "ordinal": 1,
        "total": 2,
        "next": 2,
        "content": chunk,
        "content_bytes": len(chunk.encode()),
        "acknowledgement": "a" * 64,
        "materials": None,
        "binding": "running",
        "ready_for_work": False,
    }
    assert len(packet_response(value)) <= PACKET_RESPONSE_LIMIT
    arguments = {"action": "read_packet", "chunk": 1}
    params = {"name": "factory_dispatch", "arguments": arguments}
    with patch.object(macos_worker, "_mcp_send", return_value=value):
        mac_result = macos_worker._mcp_dispatch(
            "tools/call", params, "unused", "work", "a" * 32, {}, ""
        )

    request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    stdin = SimpleNamespace(buffer=io.BytesIO((json.dumps(request) + "\n").encode()))
    stdout = io.StringIO()
    with (
        patch("sys.stdin", stdin),
        patch("sys.stdout", stdout),
        patch.object(linux_supervisor, "_pilot_mcp_request", return_value=value),
    ):
        linux_supervisor._pilot_mcp_stdio("/unused", "work", "a" * 32)
    linux_result = json.loads(stdout.getvalue())["result"]

    for result in (mac_result, linux_result):
        assert not result.get("isError")
        content = result["content"]
        assert isinstance(content, list)
        text = content[0]["text"]
        assert isinstance(text, str)
        assert json.loads(text) == value
        assert len(text.encode()) <= PACKET_RESPONSE_LIMIT
        if expected_bytes is not None:
            assert len(text.encode()) == expected_bytes
            assert text == json.dumps(value)


@pytest.mark.level("unit")
def test_other_native_tool_results_keep_ascii_escaping() -> None:
    value = {"message": "Привет 🌲"}
    arguments: dict[str, object] = {"action": "submit_report", "draft": {}, "receipt_ids": []}
    with patch.object(macos_worker, "_mcp_send", return_value=value):
        mac_result = macos_worker._mcp_tool_result("unused", arguments)
    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "factory_dispatch", "arguments": arguments},
    }
    stdin = SimpleNamespace(buffer=io.BytesIO((json.dumps(request) + "\n").encode()))
    stdout = io.StringIO()
    with (
        patch("sys.stdin", stdin),
        patch("sys.stdout", stdout),
        patch.object(linux_supervisor, "_pilot_mcp_request", return_value=value),
    ):
        linux_supervisor._pilot_mcp_stdio("/unused", "work", "a" * 32)
    linux_result = json.loads(stdout.getvalue())["result"]
    for result in (mac_result, linux_result):
        content = result["content"]
        assert isinstance(content, list)
        assert content[0]["text"] == json.dumps(value)
