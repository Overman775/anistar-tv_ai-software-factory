"""Managed Review ingress feedback stays actionable and bounded."""

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from factory.isolated_runs import macos_worker


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("review_evidence", ("evidence", "schema", "citations")),
        (
            "review_test_context",
            (
                "test_context",
                "test_context_submission",
                "operation number",
                "explained",
                "unclear",
                "nonempty reason",
            ),
        ),
        ("review_test_reading", ("bound reading", "fragments", "entire old source")),
        ("review_reply", ("directions", "gate", "NOT_APPLICABLE", "diff citations")),
        ("qa_resolution_evidence", ("source_evidence_locations", "path", "side", "range")),
        ("qa_effect_evidence", ("effects", "requirement_id", "evidence", "quote", "line")),
        ("qa_reply", ("QA", "schema", "identity", "verdict")),
    ],
)
def test_managed_review_rejection_guidance(code: str, expected: tuple[str, ...]) -> None:
    response = {"ok": False, "code": code, "message": "private server detail"}
    connection = MagicMock()
    connection.makefile.return_value = io.BytesIO(json.dumps(response).encode() + b"\n")
    with (
        patch("factory.isolated_runs.macos_worker.socket.socket") as sock,
        pytest.raises(ValueError) as caught,
    ):
        sock.return_value.__enter__.return_value = connection
        macos_worker._mcp_send("channel", {"action": "review-submit"}, timeout=1)
    message = str(caught.value)
    assert all(part in message for part in expected)
    assert "Resubmit on this assignment." in message
    assert "private server detail" not in message


@pytest.mark.level("unit")
def test_unknown_rejection_remains_generic() -> None:
    response = {"ok": False, "code": "unknown", "message": "private server detail"}
    connection = MagicMock()
    connection.makefile.return_value = io.BytesIO(json.dumps(response).encode() + b"\n")
    with (
        patch("factory.isolated_runs.macos_worker.socket.socket") as sock,
        pytest.raises(
            ValueError, match="^Worker request rejected; correct the assigned fields\\.$"
        ),
    ):
        sock.return_value.__enter__.return_value = connection
        macos_worker._mcp_send("channel", {"action": "review-submit"}, timeout=1)
