"""Verifier finding omissions are rejected before the protected handoff."""

import json
import os
import socket
import tempfile
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from factory.environment import use_environment
from factory.isolated_runs import macos_worker
from factory.isolated_runs.binding import CONTROL, Binding
from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress
from factory.runtime.workflow_core import graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
@pytest.mark.parametrize("omitted", ["all", "one", "none", "blocked"])
def test_verifier_corrects_omitted_findings_on_same_dispatch(omitted: str) -> None:
    with ExitStack() as cleanup:
        f = WorkflowFixture(cleanup.callback)
        f.require_fixture_review()
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        assert f.verify()["outcome"] == "PASS"
        f.start("review-label")
        ids = ["REV-1", "REV-2"] if omitted != "none" else []
        if ids:
            issued = [
                {
                    "id": fid,
                    "status": "open",
                    "blocking": True,
                    "owner_role": "implementer",
                    "summary": "Private detail",
                    "evidence": "Defect observed",
                }
                for fid in ids
            ]
            f.ledger.finish(
                "review-label",
                f.report("review-label", "FAIL", findings=issued, verdict="NEEDS_WORK"),
            )
            f.ledger.retry("write-label", "review", "Fix", "Workers stopped")
            f.start("write-label")
            f.ledger.finish(
                "write-label",
                f.report(
                    "write-label",
                    finding_updates=[
                        {"id": fid, "status": "ready", "evidence": "Corrected"} for fid in ids
                    ],
                ),
            )
            assert f.verify()["outcome"] == "PASS"
            f.start("review-label")
        closed = [{"id": fid, "status": "fixed", "evidence": "Rechecked"} for fid in ids]
        f.ledger.finish(
            "review-label", f.report("review-label", findings=closed, verdict="APPROVE")
        )
        node = "verifier-label"
        if node in f.ledger.next_actions().get("review_commands", {}):
            f.ledger.sync_review(node)
        f.start(node)
        requirements = f.ledger.packet(node)["verifier_requirements"]
        assessments = {
            key: {
                "source": item["source"],
                "status": "confirmed",
                "observation": "Observed",
                "evidence": ["Current label"],
            }
            for key, item in requirements.items()
        }
        with f.ledger.locked():
            state = f.ledger.read()
            current = state["nodes"][node]
            current["prompt_submitted"] = True
            dispatch = current["dispatch_id"]
            f.ledger.save(
                state,
                "transport_requested",
                node=node,
                dispatch_id=dispatch,
                operation="prompt",
                session=current["handle"],
                operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
            )
        address = _attempt_address(f.ledger, node)
        control = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(f.root),
            config_path=str(state["config"]["_path"]),
            task="Inspect",
            mode="worktree",
        )
        (control / "start.json").write_text(binding.model_dump_json())
        pending = control / "pending-report.json"
        channel = (
            Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="of-", dir="/tmp")))
            / "report.sock"
        )
        report = f.report(node, verifier_assessments=assessments)
        if ids:
            report["findings"] = closed
        draft = {key: value for key, value in report.items() if key != "files"}
        if omitted == "blocked":
            draft["outcome"] = "BLOCKED"
            draft["stage_result"] = "EVIDENCE_MISSING"
            draft["findings"] = []
        before = deepcopy(state.get("review_findings", {}))
        with (
            use_environment({CONTROL: str(control)}),
            worker_report_ingress(
                f.ledger,
                address,
                channel,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                macos_pending_path=pending,
                local=True,
            ),
        ):
            if ids and omitted != "blocked":
                bad = deepcopy(draft)
                bad["findings"] = [] if omitted == "all" else closed[:1]
                reply = macos_worker._mcp_tool_result(
                    str(channel), {"draft": bad, "receipt_ids": []}
                )
                feedback = json.dumps(reply)
                assert reply.get("isError") is True
                assert all(fid in feedback for fid in (ids if omitted == "all" else ids[1:]))
                assert "Private detail" not in feedback and "report_id" not in feedback
                assert not pending.exists()
                assert f.ledger.read()["nodes"][node]["dispatch_id"] == dispatch
                assert f.ledger.read().get("review_findings", {}) == before
            reply = macos_worker._mcp_tool_result(str(channel), {"draft": draft, "receipt_ids": []})
            assert not reply.get("isError")
            assert json.loads(pending.read_bytes())["draft"] == draft
        if omitted != "blocked":
            f.ledger.finish(node, report)
            assert f.ledger.read()["nodes"][node]["status"] == "done"


@pytest.mark.level("unit")
def test_finding_feedback_rejects_untrusted_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    stream = connection.makefile.return_value.__enter__.return_value
    stream.readline.return_value = (
        json.dumps(
            {"ok": False, "code": "verifier_findings_missing", "missing": ["secret text"]}
        ).encode()
        + b"\n"
    )
    monkeypatch.setattr(socket, "socket", lambda *args: connection)
    with pytest.raises(ValueError, match="all assigned blocking Implement findings") as exc:
        macos_worker._mcp_send("unused", {}, timeout=1)
    assert "secret text" not in str(exc.value)
