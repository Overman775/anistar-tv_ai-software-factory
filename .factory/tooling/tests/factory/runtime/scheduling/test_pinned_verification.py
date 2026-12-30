"""Engine verification follows the pinned definition across a real restart."""

import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from typing import Any

import pytest

from factory import cli
from factory.runtime import graph_inputs
from factory.runtime.state_io import parse_report_draft
from tests import CLI
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class PinnedVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = f = WorkflowFixture(self.addCleanup)
        self.config = f.config_file(lambda c: c["execution"].update(workspace="shared"))
        nodes = {n["id"]: n for n in f.g["nodes"]}
        full = nodes["verify-label"]
        initial = {**deepcopy(full), "id": "first-check", "required_check_ids": ["behavior"]}
        focused = {
            **deepcopy(full),
            "id": "focused",
            "required_check_ids": ["behavior"],
            "depends_on": ["first-check"],
        }
        full["depends_on"] = ["first-check"]
        f.g["nodes"].extend([initial, focused])
        nodes["accept-label"]["depends_on"].append("focused")
        self.proposal = graph_inputs.propose(f.root, graph_inputs.PROPOSAL.validate_python(f.g))

    def cmd(self, group: str, *args: str, fresh_process: bool = False) -> Any:
        argv = [
            group,
            "--workspace",
            str(self.f.root),
            "--config",
            str(self.config),
            *args,
            "--json",
        ]
        if fresh_process:
            run = subprocess.run([*CLI, *argv], capture_output=True, text=True, check=False)
            status, stdout, stderr = run.returncode, run.stdout, run.stderr
        else:
            output, errors = StringIO(), StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                status = cli.main(argv)
            stdout, stderr = output.getvalue(), errors.getvalue()
        self.assertEqual(0, status, stdout + stderr)
        return json.loads(stdout)["result"]

    def start(self, node: str) -> dict[str, Any]:
        ticket = self.cmd("workflow", "status")["assignment_tickets"][node]
        return self.start_with_ticket(node, ticket)

    def start_with_ticket(self, node: str, ticket: str) -> dict[str, Any]:
        self.cmd("workflow", "claim", node, "--ticket", ticket)
        packet = self.cmd("workflow", "packet", node)
        self.cmd(
            "workflow",
            "bind",
            node,
            "worker-" + packet["node"]["agent"],
            packet["model"]["id"] or "fixture",
            "--dispatch",
            ticket,
        )
        self.assertEqual(ticket, packet["dispatch_id"])
        return dict(packet)

    def finish(self, node: str, packet: dict[str, Any]) -> None:
        draft = {
            key: packet[key]
            for key in ("node_id", "task_id", "slice_id", "run_id", "dispatch_id", "source_hash")
        }
        draft.update(terminal=True, outcome="PASS", summary="Verified fixture", checks=[])
        draft.update(
            stage_result="WRITES_READY",
            write_result={
                "code": ["lib/example.dart"],
                "tests": ["behavior"],
                "docs_current": "Internal label",
            },
        )
        raw = graph_inputs.draft_report(self.f.root, parse_report_draft(draft))
        report = self.cmd("workflow", "prepare-report", node, raw)
        self.cmd("workflow", "finish", node, report["report_id"])

    @pytest.mark.level("integration")
    def test_changed_nested_definition_after_pause(self) -> None:
        directory = self.config.parent / "graphs"
        parent = directory / "implement.yaml"
        parent.write_text(
            parent.read_text().replace(
                "verify: {operation: verification_gate}", "verify: {call: fixture-check}"
            )
        )
        child = directory / "fixture-check.yaml"
        original = (
            "id: fixture-check\nentry: check\nnodes:\n  check: {operation: verification_gate}\n"
        )
        child.write_text(original)
        first = self.cmd("workflow", "init", self.proposal, fresh_process=True)["run_id"]
        self.finish("write-label", self.start("write-label"))
        saved = self.cmd("workflow", "status")["verification_tickets"]
        self.assertEqual({"first-check"}, set(saved))
        self.cmd("workflow", "pause", "Paused before issuing the engine ticket")
        child.write_text(original.replace("verification_gate", "observe_attempt"))
        self.cmd("workflow", "resume", fresh_process=True)

        first_receipt = None
        for node in ("first-check", "focused", "verify-label"):
            status = self.cmd("workflow", "status")
            self.assertNotIn(node, status["assignment_tickets"])
            ticket = status["verification_tickets"][node]
            receipt = self.cmd("workflow", "verify", node, "--ticket", ticket)
            self.assertEqual("PASS", receipt["outcome"])
            if node == "first-check":
                self.assertEqual(saved[node], ticket)
                first_receipt = receipt["receipts"]["behavior"]
        self.cmd("workflow", "accept", "accept-label")
        self.cmd("workflow", "archive", "completed", "All three checks accepted")
        self.cmd("workflow", "clean")
        state = self.f.ledger.history.archived_state(self.f.root, first)
        self.assertEqual(original, state["definitions"]["fixture-check"])
        self.assertEqual(3, len(state["executions"]))
        check = self.cmd(
            "workflow",
            "explain",
            "first-check",
            "--dispatch",
            saved["first-check"],
            "--run",
            first,
            fresh_process=True,
        )
        assert isinstance(first_receipt, str)
        observed = check["checks"][first_receipt]
        self.assertEqual("PASS", observed["result"]["result"])
        saved_check = state["executions"][first_receipt]
        self.assertEqual(set(observed["input_scope"]), set(saved_check["files"]))
        self.assertTrue(
            set(observed["input_scope"]) - set(saved_check["spec"]["execution"].get("inputs", []))
        )

        second = self.cmd("workflow", "init", self.proposal, fresh_process=True)["run_id"]
        self.assertNotEqual(first, second)
        self.finish("write-label", self.start("write-label"))
        self.assertEqual({}, self.cmd("workflow", "status")["verification_tickets"])
        self.assertEqual(child.read_text(), self.f.ledger.read()["definitions"]["fixture-check"])
        self.assertFalse(self.f.ledger.read().get("executions"))
