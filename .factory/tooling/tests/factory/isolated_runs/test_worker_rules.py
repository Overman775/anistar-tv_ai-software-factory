"""Worker snapshot and request rules with controlled inputs."""

import json
import socket
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, create_autospec, patch, sentinel

import pytest

from factory.isolated_runs import linux_supervisor
from factory.isolated_runs.macos_worker import SnapshotRejected, _changes


@pytest.mark.level("unit")
class WorkerRuleTests(TestCase):
    def test_ownership_gate_covers_create_modify_rename_move_delete_and_factory_paths(self) -> None:
        file = {"kind": "file", "mode": 0o644}
        old_path = "work/owned/old-name.txt"
        new_path = "work/owned/sub/moved.txt"
        base: dict[str, dict[str, object]] = {
            "work/owned/allowed.txt": {**file, "sha256": "1" * 64},
            "work/owned/delete-me.txt": {**file, "sha256": "2" * 64},
            old_path: {**file, "sha256": "3" * 64},
        }
        snapshot: dict[str, dict[str, object]] = {
            "work/owned/allowed.txt": {**file, "sha256": "4" * 64},
            "work/owned/created.txt": {**file, "sha256": "5" * 64},
            new_path: {**file, "sha256": "3" * 64},
        }
        owns = (
            "work/owned/allowed.txt",
            "work/owned/created.txt",
            "work/owned/delete-me.txt",
            old_path,
            new_path,
        )
        self.assertEqual(
            _changes(base, snapshot, owns),
            [
                "work/owned/allowed.txt",
                "work/owned/created.txt",
                "work/owned/delete-me.txt",
                old_path,
                new_path,
            ],
        )
        destination_only = tuple(path for path in owns if path != old_path)
        with self.assertRaisesRegex(
            SnapshotRejected, r"^Ownership violation: work/owned/old-name\.txt$"
        ):
            _changes(base, snapshot, destination_only)

        outside = "work/outside/target.txt"
        with self.assertRaisesRegex(
            SnapshotRejected, r"^Ownership violation: work/outside/target\.txt$"
        ):
            _changes(base, {**snapshot, outside: {**file, "sha256": "6" * 64}}, owns)

        protected = ".factory/memory/workflow.sqlite3"
        with self.assertRaisesRegex(
            SnapshotRejected, r"^Ownership violation: \.factory/memory/workflow\.sqlite3$"
        ):
            _changes(
                base, {**snapshot, protected: {**file, "sha256": "7" * 64}}, (*owns, protected)
            )

        link = "work/owned/link"
        with self.assertRaisesRegex(
            SnapshotRejected, "^Symlink changes are not accepted: work/owned/link$"
        ):
            _changes(
                base,
                {
                    **snapshot,
                    link: {"kind": "symlink", "mode": 0o777, "target": "/x", "sha256": "8" * 64},
                },
                (*owns, link),
            )

    def test_stdio_tool_uses_bound_ingress_and_rejects_extra_fields(self) -> None:
        channel = "/pilot/report.sock"
        node, dispatch = "work", "a" * 32
        packet = {"action": "read_packet", "chunk": 1}
        draft = {"node_id": node, "dispatch_id": dispatch, "summary": "Work finished"}
        report = {"action": "submit_report", "draft": draft, "receipt_ids": []}
        packet_connection = create_autospec(socket.socket, instance=True)
        report_connection = create_autospec(socket.socket, instance=True)
        for connection, reply in (
            (packet_connection, b'{"ok":true,"result":{"chunk":1,"content":"assigned input"}}\n'),
            (report_connection, b'{"ok":true,"result":{"report_id":"accepted"}}\n'),
        ):
            connection.__enter__.return_value = connection
            connection.makefile.return_value = BytesIO(reply)
        socket_factory = Mock(side_effect=[packet_connection, report_connection])
        transport = SimpleNamespace(AF_UNIX=sentinel.unix_socket, socket=socket_factory)

        with patch.object(linux_supervisor, "socket", transport):
            result = linux_supervisor._pilot_mcp_request(channel, node, dispatch, packet)
            self.assertEqual(result, {"chunk": 1, "content": "assigned input"})
            self.assert_socket_request(
                packet_connection,
                channel,
                {
                    "action": "read-packet",
                    "node_id": node,
                    "dispatch_id": dispatch,
                    "chunk": 1,
                    "received": None,
                },
            )
            for rejected, expected in (
                ({**packet, "node_id": "other"}, "Invalid tool request"),
                (
                    {"action": "run_check", "check_id": "tests", "request_id": "one"},
                    "Invalid tool request",
                ),
                (
                    {**report, "draft": {**draft, "node_id": "other"}},
                    "Report identity differs from the assigned dispatch",
                ),
                (
                    {**report, "draft": {**draft, "dispatch_id": "b" * 32}},
                    "Report identity differs from the assigned dispatch",
                ),
            ):
                with self.subTest(rejected=rejected):
                    with self.assertRaisesRegex(ValueError, f"^{expected}$"):
                        linux_supervisor._pilot_mcp_request(channel, node, dispatch, rejected)
                    socket_factory.assert_called_once_with(sentinel.unix_socket)
                    packet_connection.connect.assert_called_once_with(channel)
                    packet_connection.sendall.assert_called_once()
                    report_connection.connect.assert_not_called()
                    report_connection.sendall.assert_not_called()
            result = linux_supervisor._pilot_mcp_request(channel, node, dispatch, report)

        self.assertEqual(result, {"report_id": "accepted"})
        self.assertEqual(
            socket_factory.call_args_list, [call(sentinel.unix_socket), call(sentinel.unix_socket)]
        )
        packet_connection.sendall.assert_called_once()
        self.assert_socket_request(
            report_connection,
            channel,
            {
                "draft": {"node_id": node, "dispatch_id": dispatch, "summary": "Work finished"},
                "receipt_ids": [],
            },
        )

    def assert_socket_request(
        self, connection: MagicMock, channel: str, expected: dict[str, object]
    ) -> None:
        connection.connect.assert_called_once_with(channel)
        connection.sendall.assert_called_once()
        connection.makefile.assert_called_once_with("rb")
        payload = connection.sendall.call_args.args[0]
        self.assertIsInstance(payload, bytes)
        self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(payload.count(b"\n"), 1)
        self.assertEqual(json.loads(payload), expected)
