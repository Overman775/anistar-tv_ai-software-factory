"""Verifier verdict is rejected at protected admission without losing pending data."""

import json
import os
import tempfile
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

import pytest

from factory.environment import use_environment
from factory.isolated_runs import macos_worker
from factory.isolated_runs.binding import CONTROL, Binding
from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress
from factory.runtime.workflow_core import Invalid, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def _activate(f: WorkflowFixture, node: str) -> None:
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


def _channel(cleanup: ExitStack) -> Path:
    return Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="of-", dir="/tmp"))) / "s"


@pytest.mark.level("integration")
@pytest.mark.parametrize("verdict", ["APPROVE", None, {"private": "secret"}])
def test_protected_verifier_verdict_rejection_and_retry(verdict: object) -> None:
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
        _activate(f, "review-label")
        state = f.ledger.read()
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
        judge = f.report("review-label", verdict="APPROVE")
        judge_draft = {key: value for key, value in judge.items() if key != "files"}
        channel = _channel(cleanup)
        with (
            use_environment({CONTROL: str(control)}),
            worker_report_ingress(
                f.ledger,
                _attempt_address(f.ledger, "review-label"),
                channel,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                macos_pending_path=pending,
                local=True,
            ),
        ):
            reply = macos_worker._mcp_tool_result(
                str(channel), {"draft": judge_draft, "receipt_ids": []}
            )
            assert not reply.get("isError")
            assert json.loads(pending.read_bytes())["draft"] == judge_draft
        f.ledger.finish("review-label", judge)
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
        report = f.report(node, verifier_assessments=assessments)
        draft = {key: value for key, value in report.items() if key != "files"}
        _activate(f, node)
        address = _attempt_address(f.ledger, node)
        channel = _channel(cleanup)
        pending.unlink()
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
            bad = deepcopy(draft)
            bad["verdict"] = verdict
            reply = macos_worker._mcp_tool_result(str(channel), {"draft": bad, "receipt_ids": []})
            feedback = json.dumps(reply)
            assert reply.get("isError") is True
            assert "verdict" in feedback and "Omit" in feedback and "Resubmit" in feedback
            assert "report_id" not in feedback and "secret" not in feedback
            assert not pending.exists()
            reply = macos_worker._mcp_tool_result(str(channel), {"draft": draft, "receipt_ids": []})
            assert not reply.get("isError")
            previous = pending.read_bytes()
            reply = macos_worker._mcp_tool_result(str(channel), {"draft": bad, "receipt_ids": []})
            assert reply.get("isError") is True and pending.read_bytes() == previous
            assert f.ledger.read()["nodes"][node]["dispatch_id"] == address.dispatch_id
        invalid_report = deepcopy(report)
        invalid_report["verdict"] = "APPROVE"
        with pytest.raises(Invalid, match="Verifier records criterion assessments"):
            f.ledger.finish(node, invalid_report)
        f.ledger.finish(node, report)
        assert f.ledger.read()["nodes"][node]["status"] == "done"
