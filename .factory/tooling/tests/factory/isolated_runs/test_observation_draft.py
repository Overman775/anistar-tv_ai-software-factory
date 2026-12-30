"""Native Local rejects malformed approvals while the worker can correct them."""

import json
import os
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

import pytest

from factory.checks.contracts import ObservationCheck
from factory.environment import use_environment
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.macos_worker import _mcp_tool_result
from factory.runtime import implement_runtime
from factory.runtime.contracts import CheckResult
from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress
from factory.runtime.reports import acceptance
from factory.runtime.workflow_core import graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
@pytest.mark.parametrize("field", ["assessor", "method", "category", "criteria"])
def test_observation_rejection_and_same_dispatch_correction(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as cleanup:
        fixture = WorkflowFixture(cleanup.callback)
        (behavior,) = fixture.g["tasks"]["label"]["required_checks"]
        spec: ObservationCheck = {
            "id": "view",
            "kind": "observation",
            "category": "acceptance",
            "method": "Inspect the displayed label",
            "assessor": "judge",
            "criteria": list(behavior["criteria"]),
        }
        fixture.g["tasks"]["label"]["required_checks"].append(spec)
        fixture.require_fixture_review()
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        fixture.verify()
        node = "review-label"
        fixture.start(node)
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
        valid = {**spec, "result": "PASS", "evidence": "Label matches"}
        draft = {
            key: value
            for key, value in fixture.report(
                node, stage_result="APPROVE", verdict="APPROVE", findings=[], checks=[valid]
            ).items()
            if key != "files"
        }
        # Deliberately incomplete external report data exercises the runtime boundary.
        bad = cast(CheckResult, {key: value for key, value in valid.items() if key != field})
        with pytest.raises(ValueError):
            acceptance.verify_results([spec], [bad])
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
                str(channel), {"draft": {**draft, "checks": [bad]}, "receipt_ids": []}
            )
            feedback = json.dumps(rejected)
            assert rejected.get("isError") is True
            assert "view" in feedback and field in feedback and str(control) not in feedback
            assert not pending.exists()
            assert fixture.ledger.read()["nodes"][node]["status"] == "running"
            accepted = _mcp_tool_result(str(channel), {"draft": draft, "receipt_ids": []})
            assert not accepted.get("isError")
            assert json.loads(pending.read_bytes())["draft"] == draft
            published = pending.read_bytes()
            now = 0.0
            install = implement_runtime._install_macos_report

            def expire_before_admission(*args: Any, **kwargs: Any) -> None:
                nonlocal now
                now = 29.0
                install(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(time, "monotonic", lambda: now)
                patch.setattr(implement_runtime, "_install_macos_report", expire_before_admission)
                expired = _mcp_tool_result(
                    str(channel), {"draft": {**draft, "summary": "expired"}, "receipt_ids": []}
                )
                assert expired.get("isError") is True
                assert "timed out" in json.dumps(expired)
                assert pending.read_bytes() == published

        stored = json.loads(pending.read_bytes())
        report = fixture.ledger.prepare_report(node, stored["draft"], stored["receipt_ids"])
        fixture.ledger.finish(node, report)
        fixture.ledger.accept("accept-label")


@pytest.mark.level("integration")
@pytest.mark.parametrize("additional", [False, True])
def test_verifier_rejects_borrowed_check_before_pending_and_can_correct(additional: bool) -> None:
    with ExitStack() as cleanup:
        fixture = WorkflowFixture(cleanup.callback)
        fixture.enable_verifier()
        fixture.config["implement"] = {"review_launch": "disabled"}
        (behavior,) = fixture.g["tasks"]["label"]["required_checks"]
        spec: ObservationCheck = {
            "id": "inspect-readme",
            "kind": "observation",
            "category": "acceptance",
            "method": "Inspect the displayed label",
            "assessor": "judge",
            "criteria": list(behavior["criteria"]),
        }
        fixture.g["tasks"]["label"]["required_checks"].append(spec)
        fixture.require_fixture_review()
        fixture.init()
        fixture.start("write-label")
        fixture.ledger.finish("write-label", fixture.report("write-label"))
        assert fixture.verify()["outcome"] == "PASS"
        fixture.start("review-label")
        observation = {**spec, "result": "PASS", "evidence": "Label matches"}
        fixture.ledger.finish(
            "review-label",
            fixture.report(
                "review-label",
                stage_result="APPROVED",
                verdict="APPROVE",
                findings=[],
                checks=[observation],
            ),
        )
        node = "verifier-label"
        fixture.start(node)
        requirements = fixture.ledger.packet(node)["verifier_requirements"]
        assessments = {
            key: {
                "source": item["source"],
                "status": "confirmed",
                "observation": "Observed on the current candidate.",
                "evidence": ["fixture:observation"],
            }
            for key, item in requirements.items()
        }
        extra = [{**observation, "id": "extra", "category": "additional"}] if additional else []
        draft = fixture.report(node, verifier_assessments=assessments, checks=extra)
        del draft["files"]
        invalid = {**draft, "checks": [observation, *extra]}
        with pytest.raises(ValueError, match="Check not assigned"):
            fixture.ledger.prepare_report(node, invalid, [], submit=True)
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
            rejected = _mcp_tool_result(str(channel), {"draft": invalid, "receipt_ids": []})
            assert rejected.get("isError") is True
            assert "inspect-readme" in json.dumps(rejected)
            assert not pending.exists()
            assert fixture.ledger.read()["nodes"][node]["status"] == "running"
            unknown = {**observation, "id": "ATTACKER-CONTROLLED"}
            rejected = _mcp_tool_result(
                str(channel), {"draft": {**draft, "checks": [unknown]}, "receipt_ids": []}
            )
            assert rejected.get("isError") is True
            assert "ATTACKER-CONTROLLED" not in json.dumps(rejected)
            assert not pending.exists()
            accepted = _mcp_tool_result(str(channel), {"draft": draft, "receipt_ids": []})
            assert not accepted.get("isError")
            assert json.loads(pending.read_bytes())["draft"] == draft
        report = fixture.ledger.prepare_report(node, draft, [], submit=True)
        fixture.ledger.finish(node, report)
        fixture.ledger.accept("accept-label")
