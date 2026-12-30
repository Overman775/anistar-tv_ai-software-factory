from __future__ import annotations

import sys
import unittest
from pathlib import Path

import pytest

from factory.adapters.acpx_adapter import prepare_prompt
from factory.database.provider import current_database
from factory.processes.records import ProcessRun, ProcessState
from factory.review.report_versions import versioned_report
from factory.runtime.history.document import render
from factory.runtime.scheduling.assignment import implement_packet
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.store_fixture import overwrite
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("integration")
class VerifierDeliveryTests(unittest.TestCase, WorkflowFixture):
    def setUp(self) -> None:
        WorkflowFixture.__init__(self, self.addCleanup)

    def test_protected_packet_delivers_pinned_report_and_evidence(self) -> None:
        self.enable_verifier()
        self.config["implement"] = {"review_launch": "disabled"}
        verifier = self.config["profiles"]["verifier"]
        transport = self.config["profiles"]["middle-implementer-zcode"]
        verifier["adapter"] = transport["adapter"]
        verifier["model"] = transport["model"]
        verifier["runner"] = "acpx"
        verifier["harness"] = "zcode"
        verifier["connection"] = "zcode"
        self.config["acpx"]["command"] = sys.executable
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        self.assertEqual("PASS", self.verify()["outcome"])
        node = "verifier-label"
        self.claim(node)

        first = {
            "snapshot_id": "a" * 64,
            "pipeline_status": "COMPLETE",
            "code_verdict": "APPROVE",
            "checks": [{"id": "same-snapshot-check", "result": "PASS"}],
        }
        second = {**first, "checks": [{"id": "later-check", "result": "FAIL"}]}
        run = current_database().processes.create(
            self.root,
            ProcessRun(
                run_id="code-review-" + "b" * 28,
                process="code-review",
                subject={"rules_policy": {}},
                definitions={},
                handlers={},
                state=ProcessState(
                    phase="completed",
                    terminal="completed",
                    facts={"final": [{"result": first}, {"result": second}]},
                ),
                revision=0,
            ),
        )
        reference, _ = versioned_report(run, 1)
        state = self.ledger.read()
        state["review_bindings"] = {
            node: {
                "key": "fixture",
                "snapshot_id": reference["snapshot_id"],
                "obligations": "fixture",
                "report": reference,
            }
        }
        direct = implement_packet(state, node)
        self.assertEqual(direct["review_report"], reference)
        self.assertIn("--version 1", direct["review_report_command"])
        self.assertNotIn("review_report_result", direct)
        linux = implement_packet(state, node, managed_linux=True)
        self.assertEqual(linux["review_report_result"], first)
        self.assertNotIn("review_report_command", linux)

        wrong = reference.copy()
        wrong["sha256"] = "0" * 64
        state["review_bindings"][node]["report"] = wrong
        overwrite(self.ledger, state)
        with self.assertRaisesRegex(Invalid, "does not match its accepted reference"):
            prepare_prompt(self.ledger, node, pilot_tool=True, managed_linux=False)
        self.assertNotIn("packet_file", self.ledger.read()["nodes"][node])

        state["review_bindings"][node]["report"] = reference
        overwrite(self.ledger, state)
        prepared = prepare_prompt(self.ledger, node, pilot_tool=True, managed_linux=False)
        frozen = self.stored_packet(node)
        self.assertEqual(frozen["review_report"], reference)
        self.assertEqual(frozen["review_report_result"], first)
        self.assertNotIn("review_report_command", frozen)
        self.assertIn("factory_dispatch", frozen["report_command"])
        self.assertEqual(Path(prepared["prompt"]).read_bytes(), render(frozen))
