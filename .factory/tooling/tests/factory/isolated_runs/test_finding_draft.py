"""Registered finding identity is checked before a native draft is acknowledged."""

from __future__ import annotations

import json
import socket
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from factory.environment import use_environment
from factory.isolated_runs import macos_worker
from factory.isolated_runs.binding import CONTROL, Binding
from factory.runtime.implement_runtime import _attempt_address, _install_macos_report
from factory.runtime.reports.review_findings import FindingHandoffError, validate_reviewer_identity
from factory.runtime.state_io import DRAFT
from factory.runtime.workflow_core import graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("summary", "changed secret"),
        ("blocking", False),
        ("owner_role", "doc-writer"),
        ("owner_node_id", "another-writer"),
    ],
)
def test_registered_finding_rejected_before_pending_and_corrected(
    tmp_path: Path, field: str, value: object
) -> None:
    with ExitStack() as cleanup:
        f = WorkflowFixture(cleanup.callback)
        f.require_fixture_review()
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        assert f.verify()["outcome"] == "PASS"
        f.start("review-label")
        f.ledger.finish(
            "review-label",
            f.report(
                "review-label",
                "FAIL",
                verdict="NEEDS_WORK",
                findings=[
                    {
                        "id": "REV-1",
                        "status": "open",
                        "blocking": True,
                        "owner_role": "implementer",
                        "summary": "registered secret",
                        "evidence": "original evidence",
                    }
                ],
            ),
        )
        f.ledger.retry("write-label", "review", "Fix", "Workers stopped")
        f.start("write-label")
        f.ledger.finish(
            "write-label",
            f.report(
                "write-label",
                finding_updates=[
                    {
                        "id": "REV-1",
                        "status": "ready",
                        "evidence": "fixed",
                    }
                ],
            ),
        )
        assert f.verify()["outcome"] == "PASS"
        f.start("review-label")
        with f.ledger.locked():
            state = f.ledger.read()
            current = state["nodes"]["review-label"]
            current["prompt_submitted"] = True
            f.ledger.save(
                state,
                "transport_requested",
                node="review-label",
                dispatch_id=current["dispatch_id"],
                operation="prompt",
                session=current["handle"],
                operation_key=graph_identity([state["run_id"], current["dispatch_id"], "prompt"]),
            )
        address = _attempt_address(f.ledger, "review-label")
        control = tmp_path.resolve()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(f.root),
            config_path=str(state["config"]["_path"]),
            task="Fix local fixture",
            mode="worktree",
        )
        (control / "start.json").write_text(binding.model_dump_json())
        pending = control / "pending-report.json"
        finding: dict[str, Any] = {"id": "REV-1", "status": "fixed", "evidence": "rechecked"}
        report = f.report("review-label", verdict="APPROVE", findings=[finding])
        draft = {key: item for key, item in report.items() if key != "files"}
        bad = deepcopy(draft)
        bad["findings"][0][field] = value
        before = deepcopy(f.ledger.read()["review_findings"])
        qualified_state = deepcopy(f.ledger.read())
        qualified_state["graph"]["tasks"]["integration"] = deepcopy(
            qualified_state["graph"]["tasks"]["label"]
        )
        qualified_state["graph"]["tasks"]["integration"]["kind"] = "integration"
        qualified_state["graph"]["tasks"]["integration"]["depends_on"] = ["label"]
        qualified_node = deepcopy(
            next(item for item in qualified_state["graph"]["nodes"] if item["id"] == "review-label")
        )
        qualified_node["task"] = "integration"
        qualified_draft = deepcopy(bad)
        qualified_draft["findings"][0]["task_id"] = "label"
        with pytest.raises(FindingHandoffError) as qualified_error:
            validate_reviewer_identity(
                qualified_state, qualified_node, DRAFT.validate_python(qualified_draft)
            )
        assert qualified_error.value.finding_id == "label:REV-1"
        assert qualified_error.value.missing == [field]
        with use_environment({CONTROL: str(control)}):
            with pytest.raises(FindingHandoffError) as exc:
                _install_macos_report(f.ledger, address, pending, bad, [])
            assert (exc.value.code, exc.value.finding_id, exc.value.missing) == (
                "finding_identity",
                "REV-1",
                [field],
            )
            assert not pending.exists()
            assert f.ledger.read()["review_findings"] == before
            _install_macos_report(f.ledger, address, pending, draft, [])
            unchanged = deepcopy(draft)
            unchanged["findings"][0][field] = dict(before["label"]["REV-1"])[field]
            _install_macos_report(f.ledger, address, pending, unchanged, [])
            _install_macos_report(f.ledger, address, pending, draft, [])
            assert json.loads(pending.read_bytes())["draft"] == draft
        f.ledger.finish("review-label", report)
        assert f.ledger.read()["review_findings"]["label"]["REV-1"]["status"] == "fixed"


@pytest.mark.level("unit")
def test_client_feedback_names_only_bounded_id_and_field(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    stream = connection.makefile.return_value.__enter__.return_value
    stream.readline.return_value = (
        json.dumps(
            {
                "ok": False,
                "code": "finding_identity",
                "finding_id": "task-a:REV-1",
                "missing": ["summary"],
            }
        ).encode()
        + b"\n"
    )
    monkeypatch.setattr(socket, "socket", lambda *args: connection)
    with pytest.raises(ValueError, match="summary for finding task-a:REV-1") as exc:
        macos_worker._mcp_send("unused", {}, timeout=1)
    assert "secret" not in str(exc.value)


@pytest.mark.level("unit")
def test_client_rejects_untrusted_feedback_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    stream = connection.makefile.return_value.__enter__.return_value
    stream.readline.return_value = (
        json.dumps(
            {
                "ok": False,
                "code": "finding_identity",
                "finding_id": "REV-1",
                "missing": [["untrusted"]],
            }
        ).encode()
        + b"\n"
    )
    monkeypatch.setattr(socket, "socket", lambda *args: connection)
    with pytest.raises(ValueError, match="Restore registered finding identity fields"):
        macos_worker._mcp_send("unused", {}, timeout=1)
