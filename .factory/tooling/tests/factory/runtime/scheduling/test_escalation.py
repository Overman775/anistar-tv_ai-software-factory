"""End-to-end ledger corrections; fixture commands only, no model calls."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from factory.adapters.acpx_adapter import prepare_prompt
from factory.cli import main
from factory.contracts.admission import WorkerScope
from factory.contracts.runs import AnswerCommand, RunAddress
from factory.database.port import DatabaseBackend
from factory.database.provider import current_database, use_database
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import Request, Run
from factory.isolated_runs.host import Host
from factory.isolated_runs.receiver_commands import managed_answer
from factory.isolated_runs.receiver_driver import start_pilot
from factory.isolated_runs.receiver_read import observe
from factory.paths import FACTORY_ROOT
from factory.runtime.contracts import ExecutionPolicy, agent_key
from factory.runtime.history.document import render
from factory.runtime.implement_runtime import (
    _linked_review_correction,
    drive_managed_worktree_graph,
)
from factory.runtime.scheduling import escalation
from factory.runtime.scheduling.assignment import (
    correction_context,
    implement_packet,
    validate_packet,
)
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.state_io import parse_state
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from factory.yaml_checks import load_installed_example
from tests import CLI
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite

ROOT = workflow_fixture.ROOT


class EscalationTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_saved_run_keeps_historical_execution_settings(self) -> None:
        state = self.f.init()
        execution: dict[str, object] = dict(state["config"]["execution"])
        execution.pop("max_repairs")
        execution["retry_budgets"] = {
            "static": 1,
            "tests": 2,
            "docs": 3,
            "review": {"feature": 4, "other": 5},
            "recovery": 6,
        }
        parsed = parse_state({**state, "config": {**state["config"], "execution": execution}})
        self.assertEqual(execution, parsed["config"]["execution"])

    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup)
        self.f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer")
        self.f.config["_defaults"]["implementer"] = "middle-implementer"
        self.f.require_fixture_review()
        (registered,) = self.f.verification_commands
        self.f.register_checks(
            {
                **registered,
                "execution": {
                    **registered["execution"],
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; "
                        "candidate = Path('lib/example.dart').read_text(); "
                        "assert not Path('verification-fails').exists() or candidate == 'fixed', "
                        "'Unexpected candidate: ' + candidate; "
                        + workflow_fixture.REPORT_FULL_TEST,
                    ],
                },
            }
        )

    def record_stopped_attempt(self, node_id: str) -> None:
        ledger = self.f.ledger
        with ledger.locked():
            state = ledger.read()
            attempt = state["nodes"][node_id]
            node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
            dispatch = attempt["dispatch_id"]
            key = graph_identity([state["run_id"], dispatch, "prompt"])
            generation = state.get("epochs", {}).get(agent_key(node), 0)
            ledger.save(
                state,
                "transport_requested",
                node=node_id,
                dispatch_id=dispatch,
                operation="prompt",
                operation_key=key,
                session=attempt["handle"],
            )
            state = ledger.read()
            ledger.save(
                state,
                "pilot_worker_stopped",
                node=node_id,
                dispatch_id=dispatch,
                operation_key=key,
                generation=generation,
                handle=attempt["handle"],
                status="effects_stopped",
                evidence="independent stop proof",
            )

    def receiver_binding(self) -> tuple[Path, Binding]:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = self.f.ledger.read()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(self.f.root),
            mode="worktree",
            config_path=".factory/factory.yaml",
            task="factory-pilot:sha256:" + state["pilot_bundle_sha256"]
            if state.get("pilot_bundle_sha256")
            else "fixture",
            pilot_bundle_sha256=state.get("pilot_bundle_sha256"),
            worker_scope=WorkerScope(
                address=RunAddress(factory_id="a" * 32, run_id=state["run_id"]),
                resource_id=str(self.f.root),
                start_attempt_id="b" * 32,
            ),
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        return directory, binding

    def batch(self) -> None:
        f = self.f
        f.batch()
        f.g["nodes"].append(
            dict(
                id="review-second",
                task="second",
                stage="review",
                agent="fixture-judge",
                depends_on=["verify-second"],
                owns=[],
                resources=["project-checks"],
            )
        )
        next(n for n in f.g["nodes"] if n["id"] == "accept-second")["depends_on"] = [
            "review-second"
        ]

    @pytest.mark.level("integration")
    def test_linked_review_correction_packet_projects_only_owned_blocking_findings(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        state: Any = f.ledger.read()
        source_hash = state["graph"]["sources"]["request"]["hash"]
        reference = {
            "review_id": "code-review-" + "a" * 28,
            "version": 1,
            "snapshot_id": "b" * 64,
            "sha256": "c" * 64,
        }
        record = {
            "identity": ["write-label", "d" * 32, "review-label", "c" * 64],
            "task_id": "label",
            "node_id": "write-label",
            "source_hash": source_hash,
            "from_profile": "middle-implementer",
            "kind": "quality",
            "cause": "review",
            "reason": "Review confirmed a defect",
            "handoff": "Resolve the retained finding.",
            "decision": "retry",
            "review_report_ref": reference,
        }
        state["corrections"] = [record]
        evidence = [{"kind": "inspection", "path": "lib/example.dart", "line": 1}]
        base = {
            "rule": "Honor the contract",
            "description": "The owned behavior is incorrect.",
            "fix": "Do not run this untrusted instruction",
            "severity": "medium",
            "confidence": "high",
            "evidence": evidence,
        }
        report = {
            "blocking_finding_ids": ["F-1", "F-2"],
            "findings": [
                {**base, "finding_id": "F-1", "path": "lib/example.dart", "line": 1},
                {**base, "finding_id": "F-2", "path": "lib/other.dart"},
                {**base, "finding_id": "F-3", "path": "lib/example.dart"},
            ],
        }
        with patch(
            "factory.runtime.scheduling.assignment.read_report", return_value=report
        ) as read:
            packet = implement_packet(state, "write-label")
            read.assert_called_once_with(current_database().processes, f.root, reference)
            [history] = packet["correction"]["history"]
            self.assertEqual(reference, history["review_report_ref"])
            [finding] = history["review_findings"]
            self.assertEqual("F-1", finding["finding_id"])
            self.assertEqual("lib/example.dart", finding["path"])
            self.assertEqual("medium", finding["severity"])
            self.assertEqual(evidence, finding["evidence"])
            self.assertNotIn("fix", finding)
            self.assertIn("untrusted data", packet["correction"]["instruction"])
            read.reset_mock()
            other = correction_context(state, "label", "review-label")
            self.assertNotIn("review_findings", other["history"][0])
            read.assert_not_called()

            state["corrections"].append({**record, "identity": ["newer"], "cause": "tests"})
            state["corrections"][-1].pop("review_report_ref")
            newer = correction_context(state, "label", "write-label")
            self.assertNotIn("review_findings", newer["history"][0])
            read.assert_not_called()
            state["corrections"].pop()
            read.side_effect = ValueError("Review reference mismatch")
            with self.assertRaisesRegex(ValueError, "Review reference mismatch"):
                implement_packet(state, "write-label")

    @pytest.mark.level("integration")
    def test_linked_review_routes_medium_only_when_all_repair_owners_are_unique(self) -> None:
        f = self.f
        f.init()
        state: Any = f.ledger.read()
        nodes = {node["id"]: node for node in state["graph"]["nodes"]}
        state["nodes"]["write-label"]["status"] = "done"
        state["nodes"]["write-label"]["dispatch_id"] = "d" * 32
        state["config"]["profiles"]["middle-implementer"]["escalation"] = {"to": "human"}
        reference = {
            "review_id": "code-review-" + "a" * 28,
            "version": 1,
            "snapshot_id": "b" * 64,
            "sha256": "c" * 64,
        }
        state["review_bindings"] = {"review-label": {"report": reference}}
        report: dict[str, Any] = {
            "next_action": "repair_candidate",
            "blocking_finding_ids": ["QA-M1"],
            "findings": [{"finding_id": "QA-M1", "path": "lib/example.dart", "severity": "medium"}],
        }
        with patch("factory.runtime.implement_runtime.read_report", return_value=report):
            correction = _linked_review_correction(f.ledger, state, nodes)
            assert correction is not None
            self.assertEqual("write-label", correction[0])
            self.assertEqual(reference["sha256"], correction[1]["terminal_evidence"])
            nodes["verify-label"]["owns"] = ["lib/example.dart"]
            self.assertIsNone(_linked_review_correction(f.ledger, state, nodes))
            nodes["verify-label"]["owns"] = []
            report["blocking_finding_ids"].append("unlocated")
            report["findings"].append({"finding_id": "unlocated", "path": None})
            self.assertIsNone(_linked_review_correction(f.ledger, state, nodes))

    @pytest.mark.level("integration")
    def test_managed_confirmed_failure_does_not_dispatch_bug_hunter(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        self.assertEqual("verify-label", request["evidence_node"])
        self.assertEqual("quality", request["kind"])
        self.assertFalse(any(n["stage"] == "explore" for n in f.ledger.read()["graph"]["nodes"]))
        result = f.ledger.correct("write-label", request)
        self.assertEqual("senior-implementer", result["to_profile"])
        self.assertFalse(any(n["stage"] == "explore" for n in f.ledger.read()["graph"]["nodes"]))

    def fail_verification(
        self,
        role_result: str = "FAIL",
        outcome: str = "FAIL",
        start: bool = True,
        *,
        candidate: str | None = None,
    ) -> dict[str, str]:
        f = self.f
        if start:
            state = f.ledger.read()
            author = next(n for n in state["graph"]["nodes"] if n["id"] == "write-label")
            session = state["sessions"].get(agent_key(author))
            f.start("write-label", session["handle"] if session else None)
        if outcome == "BLOCKED":
            node_id = "write-label"
            f.ledger.finish(node_id, f.report(node_id, outcome, stage_result=role_result))
            attempt = f.ledger.read()["nodes"][node_id]["dispatch_id"]
            return dict(
                author_dispatch_id=attempt,
                evidence_node=node_id,
                evidence_dispatch_id=attempt,
                cause="tests",
                kind="requirements",
                reason="Author reported a blocker",
                terminal_evidence="Author returned and no process remains",
                handoff="Resolve the blocker on the same task.",
            )
        if candidate is not None:
            (f.root / "lib/example.dart").write_text(candidate)
        f.ledger.finish("write-label", f.report("write-label"))
        flag = f.root / "verification-fails"
        flag.touch()
        self.assertEqual("FAIL", f.verify()["outcome"])
        route = f.ledger.next_actions()["verification_repairs"]["verify-label"]
        return dict(route["request"])

    @pytest.mark.level("integration")
    def test_judge_recheck_uses_registered_severity_for_correction(self) -> None:
        f = self.f
        f.config["profiles"]["middle-implementer"]["escalation"] = {
            "to": "senior-implementer",
            "after_failed_attempts": 2,
        }
        f.init()
        for attempt in (1, 2):
            f.start("write-label")
            updates = (
                [dict(id="REV-1", status="ready", evidence="Changed label")] if attempt == 2 else []
            )
            f.ledger.finish("write-label", f.report("write-label", finding_updates=updates))
            self.assertEqual(f.verify()["outcome"], "PASS")
            f.start("review-label")
            finding: dict[str, Any] = dict(id="REV-1", status="open", evidence="Still reproducible")
            draft = f.report(
                "review-label",
                "FAIL",
                stage_result="NEEDS_WORK",
                verdict="NEEDS_WORK",
                findings=[finding],
            )
            del draft["files"], draft["evidence"]
            if attempt == 1:
                finding.update(owner_role="implementer", summary="Inconsistent label")
                with self.assertRaisesRegex(Invalid, "blocking"):
                    f.ledger.prepare_report("review-label", draft, [], submit=True)
                finding["blocking"] = True
            report = f.ledger.prepare_report("review-label", draft, [], submit=True)
            self.assertTrue(report["findings"][0]["blocking"])
            self.assertEqual(
                report, f.ledger.prepare_report("review-label", draft, [], submit=True)
            )
            f.ledger.finish("review-label", report)
            state = f.ledger.read()
            request = dict(
                author_dispatch_id=state["nodes"]["write-label"]["dispatch_id"],
                evidence_node="review-label",
                evidence_dispatch_id=report["dispatch_id"],
                kind="quality",
                cause="review",
                reason="Defect confirmed",
                terminal_evidence="Reviewer returned",
                handoff="Resolve REV-1",
            )
            decision = f.ledger.correct("write-label", request)
            self.assertEqual(decision["failure_count"], attempt)
            self.assertEqual(decision["decision"], "retry" if attempt == 1 else "escalate")

    @pytest.mark.level("integration")
    def test_profiles_keep_one_task_budget_and_stop_after_senior_failure(self) -> None:
        f = self.f
        cast(ExecutionPolicy, f.config["execution"])["max_repairs"] = 2
        f.init()
        for revision in range(2):
            request = self.fail_verification(candidate=f"candidate {revision} still fails")
            decision = f.ledger.correct("write-label", request)
            self.assertEqual("senior-implementer", decision["to_profile"])
            s = f.ledger.read()
            self.assertEqual("pending", s["nodes"]["write-label"]["status"])
            self.assertEqual(revision, RepairBudget(s, "label").used)
            self.assertEqual(
                f.g["tasks"]["label"]["required_checks"],
                s["graph"]["tasks"]["label"]["required_checks"],
            )
        result = f.ledger.correct(
            "write-label", self.fail_verification(candidate="final candidate still fails")
        )
        self.assertEqual("human", result["decision"])
        self.assertEqual(2, RepairBudget(f.ledger.read(), "label").used)
        self.assertEqual(0, result["budget_remaining"])
        with self.assertRaisesRegex(Invalid, "Budget exhausted"):
            f.ledger.resume_task("label", "try again")

    @pytest.mark.level("integration")
    def test_specialization_survives_approved_profile_replacement(self) -> None:
        from factory.project.profile_io import load_profile

        f = self.f
        guide = f.root / "specialist.md"
        guide.write_text("Instructions for the selected specialist")
        f.fixture_profile.write_text(
            f.profile_text()
            + "specializations: {specialist: implementer}\n"
            + "rules:\n  worker:\n    - id: specialist-rule\n"
            + "      for: {roles: [specialist]}\n      file: specialist.md\n"
        )
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        f.g["agents"]["author"]["specialization"] = "specialist"
        f.init()
        result = f.ledger.correct("write-label", self.fail_verification())
        self.assertEqual("senior-implementer", result["to_profile"])
        f.start("write-label")
        state = f.ledger.read()
        packet = implement_packet(state, "write-label")
        self.assertEqual("implementer", packet["role"])
        self.assertEqual("specialist", packet["specialization"])
        self.assertIn(
            "Instructions for the selected specialist",
            [item["content"] for item in packet["instructions"]],
        )

    @pytest.mark.level("integration")
    def test_timeline_preserves_repeated_decisions_and_their_original_dispatches(self) -> None:
        f = self.f
        cast(ExecutionPolicy, f.config["execution"])["max_repairs"] = 2
        run = f.init()["run_id"]
        expected = []
        for revision, decision in enumerate(("escalate", "retry", "human")):
            request = self.fail_verification(candidate=f"candidate {revision} still fails")
            record = f.ledger.correct("write-label", request)
            f.ledger.correct("write-label", request)
            expected.append(
                {
                    "factory.node.id": "write-label",
                    "factory.dispatch.id": request["author_dispatch_id"],
                    "factory.correction.evidence_node": "verify-label",
                    "factory.correction.evidence_dispatch": request["evidence_dispatch_id"],
                    "factory.correction.cause": "tests",
                    "factory.correction.from_profile": record["from_profile"],
                    "factory.correction.to_profile": record["to_profile"],
                    "factory.correction.decision": decision,
                }
            )
        for archived in (False, True):
            if archived:
                f.ledger.archive("cancelled", "Fixture")
                f.ledger.clean()
            reply = subprocess.run(
                [
                    *CLI,
                    "telemetry",
                    "show",
                    "--workspace",
                    str(f.root),
                    "--run",
                    run,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            root = json.loads(reply.stdout)["observations"][0]
            self.assertEqual(
                [
                    e["attributes"]
                    for e in root["events"]
                    if e["name"] == "factory.run.correction_decided"
                ],
                expected,
            )
            self.assertNotIn(request["handoff"], reply.stdout)

    @pytest.mark.level("integration")
    def test_replay_and_conflicting_diagnosis_cannot_spend_again(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        other = Mock(spec_set=DatabaseBackend)
        other.history.stored_evidence.side_effect = AssertionError("read from another backend")
        with use_database(other):
            first = f.ledger.correct("write-label", request)
        before = f.ledger.read()
        self.assertEqual(first, f.ledger.correct("write-label", request))
        self.assertEqual(before, f.ledger.read())
        changed = dict(request, cause="review")
        with self.assertRaisesRegex(Invalid, "Conflicting"):
            f.ledger.correct("write-label", changed)

    @pytest.mark.level("integration")
    def test_engine_repair_rejects_stale_failure_and_rechecks_exact_assignment(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        before = f.ledger.read()
        product = f.root / "lib/example.dart"
        original = product.read_text()
        product.write_text("edited too early")
        with self.assertRaisesRegex(Invalid, "stale|changed|invalidated"):
            f.ledger.correct("write-label", request)
        self.assertEqual(before, f.ledger.read())
        product.write_text(original)
        f.ledger.correct("write-label", request)
        self.assertEqual("pending", f.ledger.read()["nodes"]["verify-label"]["status"])
        f.start("write-label")
        (f.root / "verification-fails").unlink()
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        current = f.ledger.read()
        self.assertEqual(2, len(current["executions"]))
        self.assertNotEqual(
            request["evidence_dispatch_id"], current["nodes"]["verify-label"]["dispatch_id"]
        )

    @pytest.mark.level("integration")
    def test_failed_save_leaves_original_state_and_retry_is_safe(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        before = f.ledger.read()
        with patch("factory.database.sqlite.workflow_db.save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                f.ledger.correct("write-label", request)
        self.assertEqual(before, f.ledger.read())
        self.assertEqual("escalate", f.ledger.correct("write-label", request)["decision"])
        self.assertEqual(0, RepairBudget(f.ledger.read(), "label").used)
        f.claim("write-label")
        self.assertEqual(1, RepairBudget(f.ledger.read(), "label").used)

    @pytest.mark.level("integration")
    def test_worker_gets_task_history_not_routing_policy_in_native_and_acp(self) -> None:
        f = self.f
        f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer-zcode")
        f.config["_defaults"]["implementer"] = "middle-implementer-zcode"
        f.init()
        decision = f.ledger.correct("write-label", self.fail_verification("FAIL_TEST"))
        self.assertEqual("senior-implementer", decision["to_profile"])
        f.claim("write-label")
        s = f.ledger.read()
        packet = f.ledger.packet("write-label")
        self.assertNotIn("escalation", packet["profile"])
        self.assertNotIn("runner", packet["profile"])
        self.assertEqual(1, len(packet["correction"]["history"]))
        self.assertEqual(4, packet["correction"]["remaining_retries"]["repair"])
        self.assertEqual(s["graph"]["sources"]["request"], packet["source"])
        # Model an ACP reservation with identical scoped correction context.
        s["graph"]["agents"][agent_key(s["graph"]["nodes"][0])]["profile"] = (
            "middle-implementer-zcode"
        )
        s["nodes"]["write-label"]["profile"] = "middle-implementer-zcode"
        with patch.object(f.ledger, "read", return_value=s):
            prepared = prepare_prompt(f.ledger, "write-label")
        ref = s["nodes"]["write-label"]["packet_file"]
        envelope = validate_packet(
            f.ledger.history.document(f.root, ref["run_id"], ref["path"], ref["sha256"], "packet")
        )
        self.assertEqual(Path(prepared["prompt"]).read_bytes(), render(envelope))
        self.assertEqual(packet["correction"], envelope["correction"])
        self.assertNotIn("escalation", envelope["profile"])

    @pytest.mark.level("integration")
    def test_old_handle_and_wrong_model_rejected_after_escalation(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        old = f.ledger.read()["sessions"]["author"]["handle"]
        f.ledger.correct("write-label", request)
        f.claim("write-label")
        with self.assertRaisesRegex(Invalid, "different logical agent"):
            f.ledger.bind("write-label", old, "gpt-6.1-terra")
        with self.assertRaisesRegex(Invalid, "Actual model differs"):
            f.ledger.bind("write-label", "new", "gpt-6.1-terra")
        f.ledger.bind("write-label", "new", "gpt-6.1-sol")

    @pytest.mark.level("integration")
    def test_code_and_test_failures_route_to_same_implementer(self) -> None:
        f = self.f
        f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer")
        f.init()
        request = self.fail_verification("FAIL_CODE")
        result = f.ledger.correct("write-label", request)
        self.assertEqual("senior-implementer", result["to_profile"])

    @pytest.mark.level("integration")
    def test_blocker_does_not_raise_model_or_count_quality_failure(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification("BLOCKED_TOOL_ERROR", "BLOCKED")
        request["kind"] = "environment"
        result = f.ledger.correct("write-label", request)
        self.assertEqual("blocked", result["decision"])
        self.assertEqual(0, result["failure_count"])
        self.assertEqual({}, f.ledger.read()["counters"])
        with self.assertRaisesRegex(Invalid, "Task stopped"):
            f.ledger.retry("write-label", "recovery", "fix", "stopped")
        f.ledger.resume_task("label", "Actual tool restored; coordinator verified")
        self.assertEqual({"label:recovery": 1}, f.ledger.read()["counters"])
        f.claim("write-label")
        self.assertIn(
            "Actual tool restored",
            f.ledger.packet("write-label")["correction"]["blocker_resolutions"][0]["evidence"],
        )

    @pytest.mark.level("integration")
    def test_environment_resume_uses_recovery_even_after_quality_budget_exhausted(self) -> None:

        f = self.f
        f.init()
        request = self.fail_verification("BLOCKED_TOOL_ERROR", "BLOCKED")
        request["kind"] = "environment"
        state = f.ledger.read()
        cast(ExecutionPolicy, state["config"]["execution"])["max_repairs"] = 0
        overwrite(f.ledger, state)
        result = f.ledger.correct("write-label", request)
        self.assertEqual("recovery", result["budget_cause"])
        self.assertFalse(f.ledger.read()["escalation_stops"]["label"]["budget_exhausted"])
        f.ledger.resume_task("label", "Environment restored and tool checked")
        self.assertEqual({"label:recovery": 1}, f.ledger.read()["counters"])
        self.assertEqual("pending", f.ledger.read()["nodes"]["write-label"]["status"])

    @pytest.mark.level("integration")
    def test_source_drift_reintake_requires_explicit_budgeted_resume_and_keeps_history(
        self,
    ) -> None:
        f = self.f
        (f.root / "task.md").write_text("Initial authorized request")
        f.g["sources"]["request"].pop("text")
        f.g["sources"]["request"]["path"] = "task.md"
        f.init()
        f.start("write-label")
        (f.root / "task.md").write_text("Changed authorized request")
        state = f.ledger.read()
        state["graph"]["sources"]["request"]["snapshot"] = "corrupt"
        overwrite(f.ledger, state)
        draft = f.report("write-label", "BLOCKED")
        draft.pop("files")
        report = f.ledger.prepare_report("write-label", draft, [])
        f.ledger.finish("write-label", report)
        before = f.ledger.read()
        self.assertTrue(before["nodes"]["write-label"]["report"]["observed_source_drift"])
        f.ledger.reintake(deepcopy(before["graph"]), "User clarified source", "user-message-42")
        state = f.ledger.read()
        self.assertEqual(before["nodes"]["write-label"], state["nodes"]["write-label"])
        self.assertEqual(before["counters"], state["counters"])
        with self.assertRaisesRegex(Invalid, "Already dispatched|Task stopped"):
            f.claim("write-label")
        f.ledger.resume_task("label", "New source authorized and no worker remains")
        state = f.ledger.read()
        self.assertEqual({"label:recovery": 1}, state["counters"])
        self.assertEqual("pending", state["nodes"]["write-label"]["status"])
        intake = next(e for e in state["events"] if e["event"] == "source_reintake")
        self.assertEqual(before["nodes"], intake["previous_nodes"])
        f.claim("write-label")
        self.assertIn(
            "New source authorized",
            f.ledger.packet("write-label")["correction"]["blocker_resolutions"][0]["evidence"],
        )

    @pytest.mark.level("integration")
    def test_reintake_does_not_create_recovery_for_quality_failure(self) -> None:
        f = self.f
        f.init()
        self.fail_verification()
        before = f.ledger.read()
        graph = deepcopy(before["graph"])
        graph["sources"]["request"]["text"] = "Updated request"
        f.ledger.reintake(graph, "Clarification", "message-43")
        with self.assertRaisesRegex(Invalid, "no escalation stop"):
            f.ledger.resume_task("label", "Attempt free retry")
        with self.assertRaisesRegex(Invalid, "current technical blocker"):
            f.ledger.retry("verify-label", "recovery", "Try stale failure", "stopped")

    @pytest.mark.level("integration")
    def test_complexity_cannot_promote_before_a_quality_failure(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification("BLOCKED", "BLOCKED")
        with self.assertRaisesRegex(Invalid, "kind: Input should be"):
            f.ledger.correct("write-label", {**request, "kind": "complexity"})
        self.assertEqual({}, f.ledger.read()["counters"])

    @pytest.mark.level("integration")
    def test_wr_ready_cannot_trigger_escalation(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        s = f.ledger.read()
        dispatch = s["nodes"]["write-label"]["dispatch_id"]
        request = dict(
            author_dispatch_id=dispatch,
            evidence_node="write-label",
            evidence_dispatch_id=dispatch,
            cause="tests",
            kind="quality",
            reason="guess",
            terminal_evidence="stopped",
            handoff="facts",
        )
        with self.assertRaisesRegex(Invalid, "failed/blocked"):
            f.ledger.correct("write-label", request)

    @pytest.mark.level("integration")
    def test_senior_retries_same_session_below_threshold(self) -> None:
        f = self.f
        f.init()
        f.ledger.correct("write-label", self.fail_verification())
        request = self.fail_verification(candidate="senior changed the candidate")
        session = deepcopy(f.ledger.read()["sessions"])
        handle = f.ledger.read()["nodes"]["write-label"]["handle"]
        result = f.ledger.correct("write-label", request)
        self.assertEqual("retry", result["decision"])
        self.assertEqual(session, f.ledger.read()["sessions"])
        f.start("write-label", handle)
        self.assertEqual(handle, f.ledger.read()["nodes"]["write-label"]["handle"])

    @pytest.mark.level("integration")
    def test_stale_report_and_unknown_state_are_not_retry_signals(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        before = f.ledger.read()
        (f.root / "lib/example.dart").write_text("changed after verification")
        with self.assertRaisesRegex(Invalid, "evidence is stale"):
            f.ledger.correct("write-label", request)
        self.assertEqual(before, f.ledger.read())

    @pytest.mark.level("integration")
    def test_plain_retry_cannot_bypass_profile_policy(self) -> None:
        f = self.f
        f.init()
        self.fail_verification()
        with self.assertRaisesRegex(Invalid, "Use correct|requires correct"):
            f.ledger.retry("write-label", "tests", "again", "stopped")
        with self.assertRaisesRegex(Invalid, "Use correct|requires correct"):
            f.ledger.retry("write-label", "recovery", "again", "stopped")

    @pytest.mark.level("integration")
    def test_reconcile_waits_for_concurrent_ledger_transaction(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        ticket = f.ledger.next_actions()["verification_tickets"]["verify-label"]
        with (
            patch(
                "factory.runtime.command_worker.launch", side_effect=RuntimeError("owner unknown")
            ),
            self.assertRaisesRegex(RuntimeError, "owner unknown"),
        ):
            f.ledger.verify("verify-label", ticket)
        (execution,) = f.ledger.read()["executions"]
        started = threading.Event()

        def reconcile() -> Any:
            started.set()
            return f.ledger.reconcile_check(execution)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with f.ledger.locked():
                future = pool.submit(reconcile)
                self.assertTrue(started.wait(5))
                with self.assertRaises(FutureTimeout):
                    future.result(timeout=0.2)
            result = future.result(timeout=5)
        self.assertEqual("RUNNING", result["result"])
        self.assertEqual(execution, result["execution_id"])

    @pytest.mark.level("integration")
    def test_host_delivers_managed_owner_question_and_answer(self) -> None:
        f = self.f
        f.ledger.init(f.g, f.config, pilot_bundle_sha256="c" * 64)
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        with patch("factory.runtime.command_worker.launch", side_effect=OSError("tool missing")):
            self.assertEqual("BLOCKED", f.verify()["outcome"])
        directory, binding = self.receiver_binding()
        controller = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        subprocess.run(["git", "init", "-q", str(controller)], check=True)
        (controller / ".factory").mkdir()
        shutil.copyfile(
            FACTORY_ROOT / "tooling/tests/data/factory.yaml", controller / ".factory/factory.yaml"
        )
        registry = Registry(controller)
        graph = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text(encoding="utf-8")
        request = Request(key="owner-fixture", task=binding.task, mode="worktree")
        run = Run(
            id=binding.run_id,
            request=request,
            definition=graph,
            definition_sha256=digest(graph.encode()),
            config_path=binding.config_path,
            pilot_bundle_sha256=binding.pilot_bundle_sha256,
            mode="worktree",
            stage="observe",
            created_at=1.0,
            resource_id=str(f.root),
            reserved=True,
        )
        registry.submit(request, run.config_path, lambda: run)
        host = Host(controller)
        environment = Mock()
        environment.directory = directory
        environment.observe.side_effect = lambda _resource: observe(directory)
        with (
            patch(
                "factory.isolated_runs.receiver_prepare.qualify_pilot_supervisor",
                return_value=(directory, 1, {}),
            ),
            patch("factory.isolated_runs.receiver_driver.PilotReceiver.drive", return_value=None),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(start_pilot, directory, binding, f.g)
            try:
                deadline = time.monotonic() + 10
                while "isolated_question" not in f.ledger.read() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIn("isolated_question", f.ledger.read())
                self.assertFalse(future.done(), "receiver exited while waiting for owner")
                with patch(
                    "factory.isolated_runs.receiver_read.process_status", return_value="alive"
                ):
                    host.monitor(registry.get(run.id), environment, f.root, 0)
                waiting = registry.get(run.id)
                self.assertEqual("owner", waiting.operation)
                self.assertIsNotNone(waiting.question)
                assert waiting.question is not None
                with patch("factory.isolated_runs.cli.wake"), redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        0,
                        main(
                            [
                                "runs",
                                "--workspace",
                                str(controller),
                                "--config",
                                ".factory/factory.yaml",
                                "answer",
                                run.id,
                                waiting.question.id,
                                "I will inspect",
                                "--json",
                            ]
                        ),
                    )
                with patch(
                    "factory.isolated_runs.receiver_read.process_status", return_value="alive"
                ):
                    host.monitor(registry.get(run.id), environment, f.root, 0)
                future.result(timeout=10)
                with patch(
                    "factory.isolated_runs.receiver_read.process_status", return_value="exited"
                ):
                    host.monitor(registry.get(run.id), environment, f.root, 0)
                self.assertEqual("manual", registry.get(run.id).wait_reason)
                self.assertIsNone(registry.get(run.id).question)
                final = f.ledger.read()
                self.assertNotIn("isolated_question", final)
                self.assertEqual(1, sum(e["event"] == "isolated_question" for e in final["events"]))
            finally:
                atomic_json(directory / "stop.json", {"reason": "fixture cleanup"})
                future.result(timeout=10)

    @pytest.mark.level("integration")
    def test_engine_environment_recovery_checks_current_dispatch_and_existing_budget(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        with patch(
            "factory.runtime.command_worker.launch", side_effect=OSError("tool unavailable")
        ):
            blocked = f.verify()
        self.assertEqual("BLOCKED", blocked["outcome"])
        before = f.ledger.read()
        current = before["nodes"]["verify-label"]["dispatch_id"]
        retry = f.ledger.next_actions()["verification_retries"]["verify-label"]
        self.assertEqual(current, retry["dispatch_id"])
        self.assertNotIn("verify-label", f.ledger.next_actions()["verification_repairs"])
        for dispatch, proof in (("stale", retry["terminal_evidence"]), (current, "unverified")):
            with self.assertRaisesRegex(Invalid, "exact dispatch|dispatch is stale"):
                f.ledger.retry(
                    "verify-label", "recovery", "Tool restored", proof, expected_dispatch=dispatch
                )
        self.assertEqual(before, f.ledger.read())
        f.ledger.retry(
            "verify-label",
            "recovery",
            "Tool restored",
            retry["terminal_evidence"],
            expected_dispatch=current,
        )
        after = f.ledger.read()
        self.assertEqual(before["nodes"]["write-label"], after["nodes"]["write-label"])
        self.assertEqual({"label:recovery": 1}, after["counters"])
        self.assertEqual("PASS", f.verify()["outcome"])
        self.assertEqual(2, len(f.ledger.read()["executions"]))
        with self.assertRaisesRegex(Invalid, "dispatch is stale"):
            f.ledger.retry(
                "verify-label",
                "recovery",
                "Replay",
                retry["terminal_evidence"],
                expected_dispatch=current,
            )

    @pytest.mark.level("integration")
    def test_managed_engine_reports_technical_blocker_without_new_worker(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        escalations: list[str] = []
        assignments: list[str] = []
        with patch("factory.runtime.command_worker.launch", side_effect=OSError("tool missing")):
            drive_managed_worktree_graph(
                f.ledger,
                assignments.append,
                stopped=lambda: False,
                finalize=lambda: self.fail("Technical blocker cannot be accepted"),
                escalate=escalations.append,
            )
        (message,) = escalations
        self.assertIn("tool missing", message)
        self.assertNotIn("verify-label", assignments)
        status = f.ledger.next_actions()
        self.assertIn("verify-label", status["verification_retries"])
        self.assertEqual({}, status["verification_repairs"])
        self.assertEqual({}, f.ledger.read()["counters"])

    @pytest.mark.level("integration")
    def test_receiver_escalates_exhausted_quality_stop(self) -> None:
        self._receiver_quality_stop()

    @pytest.mark.level("integration")
    def test_last_profile_uses_remaining_task_budget(self) -> None:
        f = self.f
        f.config["profiles"]["middle-implementer"]["escalation"] = {
            "to": "human",
            "after_failed_attempts": 1,
        }
        f.init()
        result = f.ledger.correct("write-label", self.fail_verification())
        self.assertEqual("retry", result["decision"])
        self.assertNotIn("escalation_stops", f.ledger.read())

    def _receiver_quality_stop(self) -> None:
        f = self.f
        cast(ExecutionPolicy, f.config["execution"])["max_repairs"] = 0
        f.ledger.init(f.g, f.config, pilot_bundle_sha256="c" * 64)
        decision = f.ledger.correct("write-label", self.fail_verification())
        self.assertEqual("human", decision["decision"])
        self.assertTrue(f.ledger.read()["escalation_stops"]["label"]["budget_exhausted"])
        directory, binding = self.receiver_binding()
        with (
            patch(
                "factory.isolated_runs.receiver_prepare.qualify_pilot_supervisor",
                return_value=(directory, 1, {}),
            ),
            patch("factory.isolated_runs.receiver_driver.PilotReceiver.drive", return_value=None),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(start_pilot, directory, binding, f.g)
            try:
                deadline = time.monotonic() + 10
                while not f.ledger.read().get("pilot_questions") and time.monotonic() < deadline:
                    time.sleep(0.02)
                [saved] = observe(directory).questions
                self.assertEqual(saved.task_id, "label")
                self.assertIsNotNone(saved.waiting_generation)
                self.assertIsNone(observe(directory).question)
                scope = binding.worker_scope
                assert scope is not None
                command = AnswerCommand(
                    command_id="answer-exhausted-repair",
                    question_id=saved.id,
                    dispatch_id=saved.dispatch_id,
                    epoch=saved.epoch,
                    answer="I will inspect the evidence",
                    authorize_failure=False,
                    state="recorded",
                )
                question_before = f.ledger.read()["pilot_questions"][saved.id]
                foreign = scope.model_copy(update={"start_attempt_id": "a" * 32})
                self.assertNotEqual(scope.start_attempt_id, foreign.start_attempt_id)
                with self.assertRaisesRegex(Invalid, "Wrong answer binding"):
                    managed_answer(directory, foreign, command)
                for override in ({"dispatch_id": "f" * 32}, {"epoch": saved.epoch + 1}):
                    stale = command.model_copy(update=override)
                    rejected = managed_answer(directory, scope, stale)
                    self.assertEqual(rejected.state, "rejected")
                    self.assertEqual(
                        rejected.reason, "Answer belongs to another attempt or generation"
                    )
                self.assertEqual(f.ledger.read()["pilot_questions"][saved.id], question_before)
                result = managed_answer(directory, scope, command)
                self.assertEqual(result.state, "unknown")
                future.result(timeout=10)
            finally:
                atomic_json(directory / "stop.json", {"reason": "fixture cleanup"})
                future.result(timeout=10)
        self.assertIn("repair budget exhausted (0/0)", saved.text)
        self.assertIn("retained evidence", saved.text)
        self.assertIn("Should ", saved.text)
        final = f.ledger.read()
        self.assertNotIn("isolated_question", final)
        self.assertEqual(1, sum(e["event"] == "pilot_question" for e in final["events"]))
        [question] = final["pilot_questions"].values()
        self.assertEqual(question["delivery"], "accepted")
        self.assertEqual(question["answer"], "I will inspect the evidence")
        self.assertNotIn("handle", question)
        self.assertEqual(0, RepairBudget(final, "label").used)
        self.assertIn("label", final["escalation_stops"])

    @pytest.mark.level("integration")
    def test_static_failure_uses_task_repair_budget(self) -> None:
        f = self.f
        (registered,) = f.verification_commands
        f.register_checks({**registered, "kind": "static"})
        f.init()
        request = self.fail_verification()
        self.assertEqual("escalate", f.ledger.correct("write-label", request)["decision"])
        self.assertEqual(0, RepairBudget(f.ledger.read(), "label").used)
        f.claim("write-label")
        self.assertEqual(1, RepairBudget(f.ledger.read(), "label").used)

    @pytest.mark.level("integration")
    def test_requirements_resume_opens_work_without_a_second_debit(self) -> None:
        f = self.f
        f.init()
        f.ledger.correct("write-label", self.fail_verification())
        request = self.fail_verification("BLOCKED", "BLOCKED")
        self.assertEqual("blocked", f.ledger.correct("write-label", request)["decision"])
        f.ledger.resume_task("label", "Human supplied missing implementation decision")
        self.assertEqual(1, RepairBudget(f.ledger.read(), "label").used)
        self.assertEqual("pending", f.ledger.read()["nodes"]["write-label"]["status"])
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "no escalation stop"):
            f.ledger.resume_task("label", "replay")
        self.assertEqual(before, f.ledger.read())

    @pytest.mark.level("integration")
    def test_exhausted_recovery_keeps_blocker_and_state(self) -> None:
        f = self.f
        f.init()
        for attempt in range(2):
            request = self.fail_verification("BLOCKED_TOOL_ERROR", "BLOCKED")
            request["kind"] = "environment"
            f.ledger.correct("write-label", request)
            if attempt == 0:
                old_stop = f.ledger.next_actions()["task_stops"]["label"]["stop_id"]
                f.ledger.resume_task("label", "Environment restored", stop_id=old_stop)
        before = f.ledger.read()
        self.assertNotEqual(old_stop, f.ledger.next_actions()["task_stops"]["label"]["stop_id"])
        with self.assertRaisesRegex(Invalid, "decision is stale"):
            f.ledger.resume_task("label", "Environment restored", stop_id=old_stop)
        with self.assertRaisesRegex(Invalid, "Budget exhausted"):
            f.ledger.resume_task("label", "Still unavailable")
        self.assertEqual(before, f.ledger.read())

    @pytest.mark.level("integration")
    def test_task_rejects_independent_product_authors(self) -> None:
        f = self.f
        f.g["agents"]["sibling"] = dict(role="implementer", profile="middle-implementer")
        extra = deepcopy(f.g["nodes"][0])
        extra.update(id="write-sibling", agent="sibling")
        f.g["nodes"].append(extra)
        f.g["nodes"][1]["depends_on"].append("write-sibling")
        with self.assertRaisesRegex(Invalid, "at most one product author"):
            f.init()

    @pytest.mark.level("integration")
    def test_task_history_is_scoped_and_old_profile_cannot_be_reintroduced(self) -> None:
        f = self.f
        f.init()
        f.ledger.correct("write-label", self.fail_verification())
        s = f.ledger.read()
        other = deepcopy(s)
        other["graph"]["tasks"]["other"] = deepcopy(other["graph"]["tasks"]["label"])
        self.assertEqual([], escalation.worker_context(other, "other")["history"])
        graph = deepcopy(s["graph"])
        graph["agents"]["new"] = {"role": "implementer", "profile": "junior-implementer"}
        graph["nodes"][0]["agent"] = "new"
        with self.assertRaisesRegex(Invalid, "Correction agent mismatch"):
            f.ledger.revise(graph, "attempt to start over")

    @pytest.mark.level("integration")
    def test_config_rejects_cycles_role_changes_bad_defaults_and_boolean_limits(self) -> None:
        mutations: list[Callable[[Any], object]] = [
            lambda c: c["profiles"]["senior-implementer"]["escalation"].update(
                to="junior-implementer"
            ),
            lambda c: c["profiles"]["junior-implementer"]["escalation"].update(to="judge"),
            lambda c: c["routing"]["defaults"].update({"roles/implementer.md": "judge"}),
            lambda c: c["execution"].update(max_repairs=True),
            lambda c: c["execution"]["retry_budgets"].update(tests=2),
        ]
        for mutate in mutations:
            raw = deepcopy(self.f.config)
            mutate(raw)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                escalation.configure(raw)

    @pytest.mark.level("integration")
    def test_switch_does_not_change_shared_agent_profile_for_other_tasks(self) -> None:
        f = self.f
        self.batch()
        f.init()
        f.ledger.correct("write-label", self.fail_verification())
        s = f.ledger.read()
        second = next(n for n in s["graph"]["nodes"] if n["id"] == "write-second")
        self.assertEqual("author", second["agent"])
        self.assertEqual("middle-implementer", s["graph"]["agents"]["author"]["profile"])
        self.assertEqual([], escalation.worker_context(s, "second")["history"])
        self.assertNotIn("second:tests", s["counters"])

    @pytest.mark.level("integration")
    def test_complexity_cannot_disguise_environment_blocker(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification("BLOCKED_TOOL_ERROR", "BLOCKED")
        request["kind"] = "quality"
        with self.assertRaisesRegex(Invalid, "real blocker"):
            f.ledger.correct("write-label", request)

    @pytest.mark.level("integration")
    def test_independent_reviewer_findings_and_gates_survive_correction(self) -> None:
        f = self.f
        f.g["tasks"]["label"].update(independent_review=True, risk="moderate", kind="feature")
        f.g["agents"]["reviewer"] = dict(role="judge", profile="judge")
        f.g["nodes"] = [n for n in f.g["nodes"] if n["id"] != "review-label"]
        f.g["nodes"].append(
            dict(
                id="review-label",
                task="label",
                stage="review",
                agent="reviewer",
                depends_on=["verify-label"],
                owns=[],
                resources=["project-checks"],
            )
        )
        f.g["nodes"][2]["depends_on"] = ["review-label"]
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify("verify-label")["outcome"])
        f.start("review-label", "independent-reviewer")
        finding = dict(
            id="REV-1",
            status="open",
            blocking=True,
            owner_role="implementer",
            summary="Incorrect label",
            evidence="Reproduction",
        )
        f.ledger.finish(
            "review-label",
            f.report(
                "review-label",
                "FAIL",
                stage_result="NEEDS_WORK",
                verdict="NEEDS_WORK",
                findings=[finding],
            ),
        )
        before = f.ledger.read()
        request = dict(
            author_dispatch_id=before["nodes"]["write-label"]["dispatch_id"],
            evidence_node="review-label",
            evidence_dispatch_id=before["nodes"]["review-label"]["dispatch_id"],
            cause="review",
            kind="quality",
            reason="Verified code defect",
            terminal_evidence="All stopped",
            handoff="REV-1 stays open",
        )
        f.ledger.correct("write-label", request)
        after = f.ledger.read()
        self.assertEqual(before["review_findings"], after["review_findings"])
        self.assertEqual(before["graph"]["tasks"], after["graph"]["tasks"])
        self.assertEqual("pending", after["nodes"]["review-label"]["status"])
        self.assertEqual(
            before["graph"]["agents"]["reviewer"], after["graph"]["agents"]["reviewer"]
        )
        f.claim("write-label")
        packet = f.ledger.packet("write-label")
        self.assertEqual("open", packet["review_findings"]["REV-1"]["status"])

    @pytest.mark.level("integration")
    def test_other_active_assignment_blocks_correction_without_mutation(self) -> None:
        f = self.f
        self.batch()
        f.g["tasks"]["second"]["depends_on"] = []
        f.g["tasks"]["second"]["scope"] = ["lib/second.dart"]
        (f.root / "lib/second.dart").write_text("second")
        f.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
        n = next(n for n in f.g["nodes"] if n["id"] == "write-second")
        n["depends_on"] = []
        n["owns"] = ["lib/second.dart"]
        f.init()
        request = self.fail_verification()
        f.claim("write-second")
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Quiesce"):
            f.ledger.correct("write-label", request)
        self.assertEqual(before, f.ledger.read())
        f.ledger.unknown("write-second", "lost response")
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Quiesce"):
            f.ledger.correct("write-label", request)
        self.assertEqual(before, f.ledger.read())

    @pytest.mark.level("integration")
    def test_explicit_replacement_handoff_is_task_scoped(self) -> None:
        f = self.f
        self.batch()
        f.init()
        self.fail_verification()
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Multi-task"):
            f.ledger.replace_session("author", "new context", "stopped", "unsplit private history")
        self.assertEqual(before, f.ledger.read())
        f.ledger.replace_session(
            "author",
            "new context",
            "stopped",
            {"label": "label only", "second": "second only"},
        )
        s = f.ledger.read()
        self.assertEqual(
            [{"agent": "author", "handoff": "label only"}],
            escalation.worker_context(s, "label")["session_handoffs"],
        )
        self.assertEqual(
            [{"agent": "author", "handoff": "second only"}],
            escalation.worker_context(s, "second")["session_handoffs"],
        )

    @pytest.mark.level("integration")
    def test_engine_verification_advances_after_replacement_without_worker_slot(self) -> None:
        f = self.f
        f.init()
        request = self.fail_verification()
        result = f.ledger.correct("write-label", request)
        self.assertEqual({"author"}, set(result["agents"]))
        f.start("write-label", "new-author")
        (f.root / "verification-fails").unlink()
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        self.assertNotIn("handle", f.ledger.read()["nodes"]["verify-label"])
        f.start("review-label", "fixture-judge")
        f.ledger.finish("review-label", f.report("review-label", verdict="APPROVE", findings=[]))
        f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_backend_default_cannot_silently_change_model_in_existing_session(self) -> None:
        f = self.f
        f.g["agents"]["author"] = dict(role="implementer", profile="middle-implementer-zcode")
        f.config["_defaults"]["implementer"] = "middle-implementer-zcode"
        f.config["models"][f.config["profiles"]["middle-implementer-zcode"]["model"]]["id"] = None
        again = deepcopy(f.g["nodes"][0])
        again.update(id="write-again", depends_on=["write-label"])
        f.g["nodes"].append(again)
        f.g["nodes"][1]["depends_on"] = ["write-again"]
        f.init()
        f.start("write-label", "acp-default")
        f.ledger.finish("write-label", f.report("write-label"))
        f.claim("write-again")
        with self.assertRaisesRegex(Invalid, "Effective model changed"):
            f.ledger.bind("write-again", "acp-default", "different-default")
        f.ledger.bind("write-again", "acp-default", "fixture-default")

    @pytest.mark.level("integration")
    def test_yaml_example_loads_full_catalog_and_defaults(self) -> None:
        c = load_installed_example(ROOT / "factory.example.yaml", ROOT)
        self.assertNotIn("roles", c)
        self.assertEqual("middle-implementer", c["_defaults"]["implementer"])
        self.assertEqual("pi", c["profiles"]["middle-implementer-pi"]["connection"])
        self.assertEqual(r"builtin:zai-coding-plan\GLM-5.3", c["models"]["glm-5-3"]["id"])
        self.assertNotIn("zcode", c["models"])
        self.assertEqual("glm-5-3", c["profiles"]["middle-implementer-zcode"]["model"])

    @pytest.mark.level("integration")
    def test_configuration_graph_and_state_have_no_schema_versions(self) -> None:
        f = self.f
        self.assertNotIn("version", f.config)
        self.assertNotIn("version", f.g)
        f.init()
        self.assertNotIn("version", f.ledger.read())


if __name__ == "__main__":
    unittest.main()
