"""Safe feedback for unsupported keys in native finding drafts."""

import json
import socket
from typing import Any
from unittest.mock import MagicMock

import pytest

from factory.isolated_runs import macos_worker
from factory.runtime.implement_runtime import _admit_macos_draft, _parse_macos_draft
from factory.runtime.reports.review_findings import FindingHandoffError


@pytest.mark.level("unit")
@pytest.mark.parametrize("extra", ["file", "severity", "private-key"])
def test_extra_finding_field_is_located_without_values(extra: str) -> None:
    draft: dict[str, Any] = {
        "run_id": "run",
        "dispatch_id": "dispatch",
        "node_id": "review",
        "source_hash": "source",
        "terminal": True,
        "outcome": "FAIL",
        "summary": "private summary",
        "stage_result": "NEEDS_WORK",
        "verdict": "NEEDS_WORK",
        "findings": [{"id": "REV-1", "status": "open", extra: "private value"}],
    }
    with pytest.raises(FindingHandoffError) as exc:
        _admit_macos_draft("judge", draft, _parse_macos_draft(draft))
    assert exc.value.code == "finding_extra"
    assert exc.value.missing == ["0", extra if extra != "private-key" else "unknown"]
    assert "private" not in str(exc.value)
    del draft["findings"][0][extra]
    accepted = _admit_macos_draft("judge", draft, _parse_macos_draft(draft))
    assert accepted["findings"][0]["id"] == "REV-1"


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (["0", "file"], "Remove file from findings[0]"),
        (["0", "unknown"], "Remove an unsupported field from findings[0]"),
        (["0", "private-key"], "Remove unsupported fields from findings"),
    ],
)
def test_client_feedback_is_bounded(
    monkeypatch: pytest.MonkeyPatch, fields: list[str], expected: str
) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    stream = connection.makefile.return_value.__enter__.return_value
    stream.readline.return_value = (
        json.dumps({"ok": False, "code": "finding_extra", "missing": fields}).encode() + b"\n"
    )
    monkeypatch.setattr(socket, "socket", lambda *args: connection)
    with pytest.raises(ValueError) as exc:
        macos_worker._mcp_send("unused", {}, timeout=1)
    assert expected in str(exc.value)
    assert "private-key" not in str(exc.value)
