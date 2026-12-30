"""Incomplete Verifier drafts can be corrected on their original dispatch."""

import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

import pytest

from factory.environment import use_environment
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.macos_worker import _mcp_tool_result
from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress
from factory.runtime.workflow_core import graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
@pytest.mark.parametrize("minimal", [True, False])
def test_missing_verifier_assessment_rejected_before_pending(minimal: bool) -> None:
    with ExitStack() as cleanup:
        fixture = WorkflowFixture(cleanup.callback)
        fixture.enable_verifier()
        fixture.config["implement"] = {"review_launch": "disabled"}
        fixture.g["sources"]["request"]["acceptance"].append(
            {
                "id": "AC-02",
                "applies_to": "global",
                "requirement": "Second obligation",
                "verification": "Inspect it",
            }
        )
        fixture.g["tasks"]["label"]["acceptance_ids"].append("AC-02")
        fixture.g["tasks"]["label"]["required_checks"][0]["criteria"].append("AC-02")
        fixture.require_fixture_review()
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        assert fixture.verify()["outcome"] == "PASS"
        fixture.start("review-label")
        fixture.ledger.finish(
            "review-label",
            fixture.report("review-label", stage_result="APPROVED", verdict="APPROVE", findings=[]),
        )
        node = "verifier-label"
        fixture.start(node)
        requirements = fixture.ledger.packet(node)["verifier_requirements"]
        assessments = {
            key: {
                "source": item["source"],
                "status": "confirmed",
                "observation": "Observed",
                "evidence": ["fixture:evidence"],
            }
            for key, item in requirements.items()
        }
        assessments["AC-02"] = {
            "source": requirements["AC-02"]["source"],
            "status": "missing",
            "observation": "Needs evidence",
            "evidence": [],
        }
        draft = fixture.report(
            node,
            outcome="BLOCKED",
            stage_result="EVIDENCE_MISSING",
            verifier_assessments=assessments,
        )
        del draft["files"]
        del draft["evidence"]
        with fixture.ledger.locked():
            state = fixture.ledger.read()
            current = state["nodes"][node]
            current["prompt_submitted"] = True
            dispatch = current["dispatch_id"]
            fixture.ledger.save(
                state,
                "transport_requested",
                node=node,
                dispatch_id=dispatch,
                operation="prompt",
                session=current["handle"],
                operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
            )
        address = _attempt_address(fixture.ledger, node)
        control = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(fixture.root),
            config_path=str(state["config"]["_path"]),
            task="Inspect label",
            mode="worktree",
        )
        (control / "start.json").write_text(binding.model_dump_json())
        pending = control / "pending-report.json"
        channel = (
            Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="of-", dir="/tmp")))
            / "report.sock"
        )
        incomplete = (
            {"task-goal": assessments["task-goal"]}
            if minimal
            else {key: value for key, value in assessments.items() if key != "AC-02"}
        )
        with (
            use_environment({CONTROL: str(control)}),
            worker_report_ingress(
                fixture.ledger,
                address,
                channel,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                macos_pending_path=pending,
                local=True,
            ),
        ):
            rejected = _mcp_tool_result(
                str(channel),
                {"draft": {**draft, "verifier_assessments": incomplete}, "receipt_ids": []},
            )
            assert rejected.get("isError") is True
            assert "AC-02" in json.dumps(rejected)
            assert not pending.exists()
            assert fixture.ledger.read()["nodes"][node]["status"] == "running"
            accepted = _mcp_tool_result(str(channel), {"draft": draft, "receipt_ids": []})
            assert not accepted.get("isError")
            assert json.loads(pending.read_bytes())["draft"] == draft
        report = fixture.ledger.prepare_report(node, draft, [], submit=True)
        fixture.ledger.finish(node, report)
        assert fixture.ledger.read()["nodes"][node]["status"] == "blocked"
