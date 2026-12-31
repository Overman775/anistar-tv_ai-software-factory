"""Real subprocess regressions: no models, Flutter or network calls."""

from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import patch

import pytest

from factory.checks.command import EXECUTION
from factory.project.contracts import ProjectCommand
from factory.project.profile_io import load_profile
from factory.project.profile_rules import required_checks
from factory.runtime import command_worker, verification
from factory.runtime.commands.evidence import check_output, check_receipts
from factory.runtime.contracts import CommandResult, ExecutionPolicy, RoleMaterialKind
from factory.runtime.history.task_records import read_evidence
from factory.runtime.reports import role_material
from factory.runtime.state_io import parse_report_draft
from factory.runtime.transitions.checks import engine_evidence
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, digest, graph_identity
from tests import CLI, CLI_TIMEOUT
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite


class CheckRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup)

    def ready(
        self, code: str = "print('real output')", **execution: Any
    ) -> workflow_fixture.WorkflowFixture:
        f = self.f
        (registered,) = f.verification_commands
        if not execution.get("selection_files"):
            code += "\n" + workflow_fixture.REPORT_FULL_TEST
        f.register_checks(
            {
                **registered,
                "execution": EXECUTION.validate_python(
                    {
                        **registered["execution"],
                        "argv": [sys.executable, "-c", code],
                        **execution,
                    }
                ),
            }
        )
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        return f

    def ready_generator(self) -> workflow_fixture.WorkflowFixture:
        f = self.f
        output = "lib/generated.dart"
        (f.root / output).write_text("before")
        (behavior,) = f.verification_commands
        f.register_checks(
            {
                **behavior,
                "execution": {**behavior["execution"], "mode": "full", "inputs": [output]},
            }
        )
        generated: ProjectCommand = {
            "id": "generate",
            "kind": "codegen",
            "level": "slice",
            "method": "Generate the owned fixture file",
            "execution": {
                "argv": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('lib/generated.dart').write_text('ran\\n'); print('ran')",
                ],
                "cwd": ".",
                "timeout_seconds": 10,
                "outputs": [output],
            },
        }
        policy = deepcopy(f.config["_project"]["data"])
        policy["gates"].append({"id": "generator", "at": ["implement.work"], "checks": [generated]})
        f.fixture_profile.write_text(json.dumps(policy))
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        task = f.g["tasks"]["label"]
        task["scope"].append(output)
        task["required_checks"].append(
            {
                **{k: v for k, v in generated.items() if k != "level"},
                "category": "project",
                "criteria": [],
            }
        )
        f.g["nodes"][0].update(owns=[output], resources=["project-checks"])
        f.init()
        f.start("write-label")
        return f

    def report(self, result: object) -> dict[str, Any]:
        return self.f.report("write-label", checks=[result], stage_result="VERIFIED")

    def engine_result(self, check: str = "behavior", node: str = "verify-label") -> CommandResult:
        f = self.f
        f.verify(node)
        state = f.ledger.read()
        current = state["nodes"][node]["dispatch_id"]
        (record,) = [
            receipt
            for receipt in state["executions"].values()
            if receipt["dispatch_id"] == current and receipt["spec"]["id"] == check
        ]
        return record["result"]

    def wait_for_output(self, check: str, line: str) -> Path:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for record in self.f.ledger.read().get("executions", {}).values():
                if record["spec"]["id"] == check:
                    path = command_worker.artifact(self.f.root, record, "")
                    if path.exists() and line in path.read_text().splitlines():
                        return path
            time.sleep(0.02)
        self.fail(f"Did not observe command output for {check}: {line}")

    @pytest.mark.level("integration")
    def test_verification_progress_survives_restart_and_lost_linter_reply(self) -> None:
        f = self.f
        (base,) = f.verification_commands
        lint: ProjectCommand = {
            **base,
            "id": "lint",
            "kind": "static",
            "execution": {
                **base["execution"],
                "argv": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path\nimport time\nprint('started', flush=True)\n"
                    "while not Path('release-lint').exists(): time.sleep(0.02)\n",
                ],
                "timeout_seconds": 30,
            },
        }
        analysis: ProjectCommand = {**base, "id": "analysis", "kind": "static", "after": ["lint"]}
        f.register_checks(base, lint, analysis)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        ticket = f.ledger.next_actions()["verification_tickets"]["verify-label"]

        def status() -> dict[str, Any]:
            args = [*CLI, "workflow", "--workspace", str(f.root), "status", "--json"]
            return dict(
                json.loads(subprocess.check_output(args))["result"]["verification"]["verify-label"][
                    "checks"
                ]
            )

        args = [
            *CLI,
            "workflow",
            "--workspace",
            str(f.root),
            "verify",
            "verify-label",
            "--ticket",
            ticket,
            "--json",
        ]
        with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as proc:
            try:
                runs = self.wait_for_output("lint", "started")
                during = status()
                self.assertEqual("RUNNING", during["lint"]["status"])
                self.assertEqual("PENDING", during["analysis"]["status"])
                self.assertEqual(during, status())
            finally:
                (f.root / "release-lint").touch()
            self.assertEqual(0, proc.wait(timeout=30), proc.stderr.read() if proc.stderr else None)
        restored = json.loads(subprocess.check_output(args))["result"]
        self.assertEqual("started\n", runs.read_text())
        self.assertEqual("PASS", restored["outcome"])
        self.assertEqual({"behavior", "analysis", "lint"}, set(restored["receipts"]))
        self.assertEqual(during["lint"]["execution_id"], restored["receipts"]["lint"])
        state = f.ledger.read()
        self.assertEqual(3, len(state["executions"]))
        self.assertEqual(3, sum(event["event"] == "check_started" for event in state["events"]))

    @pytest.mark.level("integration")
    def test_discovery_receipt_requires_executed_file_in_before_scope(self) -> None:
        for include in (False, True):
            with self.subTest(include=include):
                f = self.f = workflow_fixture.WorkflowFixture(self.addCleanup)
                path = "lib/test_discovered.py"
                (f.root / path).write_text("print('executed test file')", encoding="utf-8")
                selection = {"mode": "full", "selected": 1, "completed": 1, "files": [path]}
                command = (
                    "import runpy; "
                    f"runpy.run_path({path!r}); "
                    f"print('FACTORY_TEST_SELECTION ' + {json.dumps(selection)!r})"
                )
                self.ready(command, selection_files=True, inputs=[path] if include else [])
                result = self.engine_result()
                record = f.ledger.read()["executions"][result["execution_id"]]
                self.assertEqual(selection, record["selection"])
                self.assertEqual("PASS" if include else "BLOCKED", result["result"])
                if include:
                    self.assertEqual(record["files"][path], record["after_files"][path])
                else:
                    self.assertIn(path, record["error"] or "")
                    self.assertNotIn(path, record["files"])

    @pytest.mark.level("integration")
    def test_author_report_binds_dispatch_receipt_and_handoff_snapshot(self) -> None:
        f = self.ready_generator()
        result = f.ledger.run_check("write-label", "generate")
        draft = self.report(result)
        draft.pop("files")
        draft.pop("task_id")
        draft.pop("slice_id")
        draft["checks"] = []
        stale = dict(draft, dispatch_id="old")
        with self.assertRaisesRegex(Invalid, "Stale report identity"):
            f.ledger.prepare_report("write-label", stale, [result["execution_id"]])
        prepared = f.ledger.prepare_report("write-label", draft, [result["execution_id"]])
        self.assertEqual([result], prepared["checks"])
        self.assertEqual("label", prepared["task_id"])
        with self.assertRaisesRegex(Invalid, "cannot be refreshed"):
            f.ledger.prepare_report("write-label", prepared, [])
        path = f.root / next(iter(prepared["files"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed after handoff")
        with self.assertRaisesRegex(Invalid, "Stale/incomplete file evidence"):
            f.ledger.finish("write-label", prepared)

    @pytest.mark.level("integration")
    def test_preparation_checks_log_once_and_finish_rechecks_it(self) -> None:
        from factory.runtime.commands import evidence as check_evidence

        f = self.ready_generator()
        result = f.ledger.run_check("write-label", "generate")
        draft = self.report(result)
        draft.pop("files")
        draft["checks"] = []
        with patch.object(
            check_evidence, "check_output", wraps=check_evidence.check_output
        ) as check:
            prepared = f.ledger.prepare_report("write-label", draft, [result["execution_id"]])
            self.assertEqual(1, check.call_count)
        assert result["result"] != "RUNNING"
        (f.root / result["evidence"]).write_text("tampered")
        with self.assertRaisesRegex(Invalid, "output missing or changed"):
            f.ledger.finish("write-label", prepared)

    @pytest.mark.level("integration")
    def test_scoped_writer_handoff_and_legacy_full_scope(self) -> None:
        for changed, inputs, legacy, accepted in (
            ("lib/other.txt", [], False, True),
            ("lib/example.dart", [], False, False),
            ("lib/input.txt", ["lib/input.txt"], False, False),
            ("lib/other.txt", None, False, False),
            ("lib/other.txt", [], True, False),
            (None, [], True, True),
        ):
            with self.subTest(changed=changed, inputs=inputs, legacy=legacy):
                f = workflow_fixture.WorkflowFixture(self.addCleanup)
                f.g["tasks"]["label"]["scope"].extend(["lib/other.txt", "lib/input.txt"])
                node = next(n for n in f.g["nodes"] if n["id"] == "write-label")
                if inputs is not None:
                    node["handoff_inputs"] = inputs
                f.init()
                f.start("write-label")
                draft = f.report("write-label")
                if legacy:
                    prepared = draft
                else:
                    draft.pop("files")
                    prepared = dict(f.ledger.prepare_report("write-label", draft, []))
                if changed is not None:
                    (f.root / changed).write_text("changed after handoff")
                if accepted:
                    f.ledger.finish("write-label", prepared)
                else:
                    with self.assertRaisesRegex(Invalid, "Stale/incomplete file evidence"):
                        f.ledger.finish("write-label", prepared)

    @pytest.mark.level("integration")
    def test_declared_input_outside_scope_is_required_for_every_handoff(self) -> None:
        f = self.f
        node = next(n for n in f.g["nodes"] if n["id"] == "write-label")
        input_path = "lib/author-input.txt"
        (f.root / input_path).write_text("original", encoding="utf-8")
        node["handoff_inputs"] = [input_path]
        f.g["tasks"]["label"]["scope"].append("lib/unowned.txt")
        f.init()
        f.start("write-label")
        legacy = f.report("write-label")
        self.assertNotIn(input_path, legacy["files"])
        with self.assertRaisesRegex(Invalid, "Stale/incomplete file evidence"):
            f.ledger.finish("write-label", legacy)
        draft = {k: v for k, v in legacy.items() if k != "files"}
        prepared = f.ledger.prepare_report("write-label", draft, [])
        self.assertIn(input_path, prepared["files"])
        self.assertNotIn("lib/unowned.txt", prepared["files"])
        full = {**legacy, "files": {**legacy["files"], **prepared["files"]}}
        (f.root / input_path).write_text("changed", encoding="utf-8")
        for report in (prepared, full):
            with self.assertRaisesRegex(Invalid, "Stale/incomplete file evidence"):
                f.ledger.finish("write-label", report)
        (f.root / input_path).write_text("original", encoding="utf-8")
        f.ledger.finish("write-label", full)
        self.assertEqual("done", f.ledger.read()["nodes"]["write-label"]["status"])

    @pytest.mark.level("integration")
    def test_graph_rejects_existing_directory_as_handoff_input(self) -> None:
        f = self.f
        node = next(n for n in f.g["nodes"] if n["id"] == "write-label")
        node["handoff_inputs"] = ["lib"]
        with self.assertRaisesRegex(Invalid, "write-label handoff_inputs.*lib"):
            f.init()

    @pytest.mark.level("integration")
    def test_disjoint_authors_take_turns_on_the_same_checkout(self) -> None:
        f = self.f
        f.parallel_graph()
        for node in f.g["nodes"]:
            if node["id"] in {"worker0", "worker1"}:
                node["handoff_inputs"] = []
        f.init()
        f.start("worker0", "handle-0")
        with self.assertRaisesRegex(Invalid, "QUEUED_COPY"):
            f.claim("worker1")
        ticket = f.ledger.read()["nodes"]["worker0"]["dispatch_id"]
        (f.root / "docs").mkdir(exist_ok=True)
        (f.root / "docs/file0.txt").write_text("Worker zero's verified documentation")
        kinds: tuple[RoleMaterialKind, ...] = ("documents", "document-review")
        for kind in kinds:
            role_material.note(
                f.ledger,
                "worker0",
                ticket,
                kind,
                {
                    "kind": kind,
                    "observation": "Checked the assigned text and its references",
                    "paths": ["docs/file0.txt"],
                },
            )
        draft = f.report("worker0", stage_result="DOCS_UPDATED")
        draft.pop("files")
        prepared = f.ledger.prepare_report("worker0", draft, [])
        f.ledger.finish("worker0", prepared)
        self.assertEqual("done", f.ledger.read()["nodes"]["worker0"]["status"])
        f.start("worker1", "handle-1")
        (f.root / "docs/file1.txt").write_text("Worker one's independent document")

    @pytest.mark.level("integration")
    def test_selected_receipt_cannot_hide_behind_matching_draft_check(self) -> None:
        f = self.ready_generator()
        result = f.ledger.run_check("write-label", "generate")
        draft = self.report(result)
        draft.pop("files")
        foreign = f.ledger.read()
        receipt = deepcopy(foreign["executions"][result["execution_id"]])
        receipt["node_id"] = "other-writer"
        receipt_result = receipt["result"]
        receipt_result["execution_id"] = "foreign-receipt"
        foreign["executions"]["foreign-receipt"] = receipt
        overwrite(f.ledger, foreign)
        with self.assertRaisesRegex(Invalid, "Stale or mismatched runner receipt"):
            f.ledger.prepare_report("write-label", draft, ["foreign-receipt"])

    @pytest.mark.level("integration")
    def test_prepare_report_rejects_invalid_and_duplicate_drafts(self) -> None:
        f = self.ready_generator()
        result = f.ledger.run_check("write-label", "generate")
        draft = self.report(result)
        draft.pop("files")
        with self.assertRaisesRegex(Invalid, "duplicates a draft check"):
            f.ledger.prepare_report("write-label", draft, [result["execution_id"]])
        draft["checks"] = [None]
        with self.assertRaisesRegex(Invalid, r"checks\.0"):
            f.ledger.prepare_report("write-label", draft, [])
        with self.assertRaisesRegex(Invalid, "Unknown report node"):
            f.ledger.prepare_report("missing", {}, [])

    @pytest.mark.level("e2e")
    def test_prepare_report_cli_accepts_stdin_and_rejects_non_object(self) -> None:
        from factory.runtime.graph_inputs import draft_report

        f = self.ready_generator()
        workflow = [*CLI, "workflow", "--workspace", str(f.root)]
        node = "write-label"
        state = f.ledger.read()
        run_id = state["run_id"]
        dispatch = state["nodes"][node]["dispatch_id"]
        checked = subprocess.run(
            [
                *CLI,
                "checks",
                "--workspace",
                str(f.root),
                "run",
                node,
                "generate",
                "--request",
                "generate",
                "--dispatch",
                dispatch,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertEqual("", checked.stderr)
        result = json.loads(checked.stdout)["result"]
        self.assertEqual("PASS", result["result"])
        execution_id = result["execution_id"]
        runs = f.root / result["evidence"]
        self.assertEqual(b"ran\n", runs.read_bytes())
        draft = f.report(node, checks=[], stage_result="VERIFIED")
        draft.pop("files")
        payload = json.dumps(draft)

        def prepare(payload: str, *receipts: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*workflow, "prepare-report", node, "-", *receipts],
                input=payload,
                capture_output=True,
                text=True,
                check=False,
            )

        submitted = prepare(payload, execution_id)
        self.assertEqual(0, submitted.returncode, submitted.stderr)
        self.assertEqual("", submitted.stderr)
        submission = json.loads(submitted.stdout)["result"]
        self.assertEqual(dispatch, submission["dispatch_id"])
        ref = submission["report_id"]
        prepared = f.ledger.runs.read_input(f.root, "submission", ref)
        assert isinstance(prepared, dict)
        self.assertEqual(
            (run_id, node, dispatch),
            (prepared["run_id"], prepared["node_id"], prepared["dispatch_id"]),
        )
        self.assertEqual([result], prepared["checks"])
        submission_path = f".factory/memory/history/{run_id}/submissions/{ref}.md"
        submission_bytes = read_evidence(f.root, submission_path, run_id=run_id)

        draft_id = draft_report(f.root, parse_report_draft(draft))
        command = [*workflow, "prepare-report", node, draft_id, execution_id]
        run = subprocess.run(command, check=True, capture_output=True, text=True)
        self.assertEqual("", run.stderr)
        self.assertEqual(submission, json.loads(run.stdout)["result"])
        for name, invalid in (("non-object", "[1]"), ("malformed JSON", "not JSON")):
            with self.subTest(stdin=name):
                denied = prepare(invalid, execution_id)
                self.assertNotEqual(0, denied.returncode)
        foreign_payload = json.dumps({**draft, "dispatch_id": "0" * 32})
        foreign = prepare(foreign_payload, execution_id)
        self.assertNotEqual(0, foreign.returncode)
        self.assertIn("Stale report identity", foreign.stderr)
        self.assertEqual(ref, f.ledger.read()["nodes"][node]["submission"]["report_id"])
        rejected = subprocess.run(
            [*workflow, "prepare-report", node, ref],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(0, rejected.returncode)
        self.assertIn("Unknown graph input for this operation", rejected.stderr)

        finished = subprocess.run(
            [*workflow, "finish", node, ref], check=True, capture_output=True, text=True
        )
        self.assertEqual("", finished.stderr)
        report_ref = f.ledger.read()["nodes"][node]["report_ref"]
        report_bytes = read_evidence(f.root, report_ref["path"], run_id=run_id)
        replay = prepare(payload, execution_id)
        self.assertEqual(0, replay.returncode, replay.stderr)
        self.assertEqual("", replay.stderr)
        self.assertEqual(submission, json.loads(replay.stdout)["result"])

        status = subprocess.run([*workflow, "status"], check=True, capture_output=True, text=True)
        self.assertEqual("", status.stderr)
        visible = json.loads(status.stdout)["result"]
        self.assertEqual(run_id, visible["run_id"])
        self.assertEqual(
            (dispatch, "PASS", report_ref),
            tuple(visible["results"][node][k] for k in ("dispatch_id", "outcome", "report_ref")),
        )
        self.assertIn("verify-label", visible["verification_tickets"])

        foreign_replay = prepare(foreign_payload, execution_id)
        self.assertNotEqual(0, foreign_replay.returncode)
        self.assertEqual("", foreign_replay.stdout)
        self.assertIn("Report needs a bound running node", foreign_replay.stderr)
        different_receipts = prepare(payload)
        self.assertNotEqual(0, different_receipts.returncode)
        self.assertIn("Report needs a bound running node", different_receipts.stderr)
        different_payload = prepare(
            json.dumps({**draft, "summary": "Different result"}), execution_id
        )
        self.assertNotEqual(0, different_payload.returncode)
        self.assertIn("Report needs a bound running node", different_payload.stderr)

        final = f.ledger.read()
        self.assertEqual("done", final["nodes"][node]["status"])
        self.assertEqual(ref, final["nodes"][node]["submission"]["report_id"])
        self.assertEqual({execution_id}, set(final["executions"]))
        self.assertEqual(b"ran\n", runs.read_bytes())
        self.assertEqual(prepared, f.ledger.runs.read_input(f.root, "submission", ref))
        self.assertEqual([result], final["nodes"][node]["report"]["checks"])
        self.assertEqual(submission_bytes, read_evidence(f.root, submission_path, run_id=run_id))
        self.assertEqual(report_bytes, read_evidence(f.root, report_ref["path"], run_id=run_id))
        self.assertEqual(
            [("report_submitted", dispatch), ("finished", dispatch)],
            [
                (event["event"], event.get("dispatch_id"))
                for event in final["events"]
                if event.get("node") == node and event["event"] in {"report_submitted", "finished"}
            ],
        )

    @pytest.mark.level("integration")
    def test_blocked_receipt_retains_modified_inputs_and_detects_later_write(self) -> None:
        f = self.ready(
            "from pathlib import Path\nimport time\nprint('ready', flush=True)\n"
            "while not Path('release-check').exists(): time.sleep(0.02)\n",
            timeout_seconds=30,
        )
        ticket = f.ledger.next_actions()["verification_tickets"]["verify-label"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(f.ledger.verify, "verify-label", ticket)
            try:
                self.wait_for_output("behavior", "ready")
                (f.root / "lib/example.dart").write_text("changed by host")
            finally:
                (f.root / "release-check").touch()
            outcome = running.result(timeout=30)
        self.assertEqual("BLOCKED", outcome.get("outcome"))
        state = f.ledger.read()
        (record,) = state["executions"].values()
        self.assertEqual("BLOCKED", record["status"])
        self.assertEqual(0, record["result"]["exit_code"])
        self.assertNotEqual(record["files"], record["after_files"])
        (f.root / "lib/example.dart").write_text("later edit")
        with self.assertRaisesRegex(Invalid, "invalidated by later write"):
            check_receipts(
                f.root,
                f.ledger.read(),
                "verify-label",
                [record["result"]],
                complete=False,
                require_pass=False,
                engine=True,
            )

    @pytest.mark.level("integration")
    def test_failed_receipt_cannot_be_used_for_pass(self) -> None:
        f = self.ready("raise SystemExit(7)")
        result = self.engine_result()
        with self.assertRaisesRegex(Invalid, "not passed"):
            check_receipts(
                f.root, f.ledger.read(), "verify-label", [result], complete=False, engine=True
            )
        self.assertFalse(f.ledger.next_actions()["acceptance"])

    @pytest.mark.level("integration")
    def test_actual_output_is_preserved_through_archive_and_cleanup(self) -> None:
        code = (
            "import json, platform, sys; "
            "print('FACTORY_CHECK_RUNTIME ' + json.dumps("
            "{'python': platform.python_version(), 'executable': sys.executable})); "
            "print('real output')"
        )
        f = self.ready(code)
        result = self.engine_result()
        self.assertEqual("PASS", result["result"])
        runtime = result["reported_runtime"]
        self.assertEqual(platform.python_version(), runtime["python"])
        self.assertEqual(Path(sys.executable).resolve(), Path(runtime["executable"]).resolve())
        output = f.root / result["evidence"]
        self.assertEqual(
            "FACTORY_CHECK_RUNTIME "
            + json.dumps(runtime)
            + "\nreal output\n"
            + workflow_fixture.FULL_TEST_SELECTION
            + "\n",
            output.read_text(),
        )
        output_bytes = output.read_bytes()
        self.assertEqual(
            runtime, f.ledger.check_results(result["execution_id"])[0]["reported_runtime"]
        )
        receipt = f.ledger.read()["executions"][result["execution_id"]]
        self.assertEqual(platform.python_version(), receipt["environment"]["factory_python"])
        f.ledger.accept("accept-label")
        run_id = f.ledger.read()["run_id"]
        f.ledger.archive("completed", "done")
        f.ledger.clean()
        self.assertFalse((f.root / result["evidence"]).exists())
        self.assertEqual(output_bytes, read_evidence(f.root, result["evidence"], run_id=run_id))

    @pytest.mark.level("integration")
    def test_missing_or_ambiguous_runtime_stays_unknown(self) -> None:
        log = self.f.root / "check.log"
        marker = 'FACTORY_CHECK_RUNTIME {"python":"3.15.2","executable":"/check/python3"}\n'
        for output in (
            "plain output\n",
            "FACTORY_CHECK_RUNTIME {}\n",
            marker + marker,
            "x" * 4097 + marker,
        ):
            with self.subTest(output=output):
                log.write_text(output, encoding="utf-8")
                self.assertIsNone(command_worker.reported_runtime(log))
        log.write_text("x" * 4097 + "\n" + marker, encoding="utf-8")
        self.assertEqual(
            {"python": "3.15.2", "executable": "/check/python3"},
            command_worker.reported_runtime(log),
        )

    @pytest.mark.level("integration")
    def test_check_waits_for_native_delivery_and_valid_confirmation(self) -> None:
        f = self.ready_generator()
        node = "write-label"
        prepared = f.ledger.prepare_packet(node, with_diagnostics=True)
        bootstrap = prepared["bootstrap"]
        meta = {
            key: bootstrap[key]
            for key in (
                "node_id",
                "path",
                "sha256",
                "run_id",
                "dispatch_id",
                "source_hash",
                "revision",
            )
        }
        with self.assertRaisesRegex(Invalid, "outstanding native packet"):
            f.ledger.run_check(node, "generate", "superseding-attempt")
        recipient = bootstrap["recipient"]
        with self.assertRaisesRegex(Invalid, "Read the bound packet"):
            f.ledger.confirm_file(node, meta, "", recipient=recipient)
        received = f.ledger.issue_file(node, meta, recipient=recipient)
        self.assertEqual(1, prepared["diagnostics"]["chunks"])
        self.assertEqual(
            len(read_evidence(f.root, meta["path"], run_id=meta["run_id"])),
            prepared["diagnostics"]["bytes"],
        )
        ack = received["acknowledgement"]
        with self.assertRaisesRegex(Invalid, "bootstrap mismatch"):
            f.ledger.confirm_file(node, {**meta, "dispatch_id": "old"}, ack, recipient=recipient)
        with self.assertRaisesRegex(Invalid, "outstanding native packet"):
            f.ledger.run_check(node, "generate")
        f.ledger.confirm_file(node, meta, ack, recipient=recipient)
        self.assertEqual("PASS", f.ledger.run_check(node, "generate")["result"])
        self.assertEqual(1, len(f.ledger.read()["executions"]))

    @pytest.mark.level("integration")
    def test_pending_delivery_on_another_node_blocks_check_until_confirmed(self) -> None:
        self.check_verification_waits_for_packet("admission")

    @pytest.mark.level("integration")
    def test_pending_delivery_after_verification_reservation_waits_for_ack(self) -> None:
        self.check_verification_waits_for_packet("prepare")

    @pytest.mark.level("integration")
    def test_pending_delivery_after_command_preparation_waits_for_ack(self) -> None:
        self.check_verification_waits_for_packet("execute")

    def check_verification_waits_for_packet(
        self, when: Literal["admission", "prepare", "execute"]
    ) -> None:
        f = self.f
        (f.root / "AGENTS.md").write_text("Ж🙂" * 6000)
        f.g["agents"]["explorer"] = {"role": "code-explorer", "profile": "code-explorer"}
        f.g["nodes"].append(
            {
                "id": "inspect-label",
                "task": "label",
                "stage": "explore",
                "agent": "explorer",
                "depends_on": ["write-label"],
                "owns": [],
                "resources": [],
            }
        )
        f.g["nodes"][2]["depends_on"].append("inspect-label")
        self.ready()
        verify_node = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][verify_node]
        node = "inspect-label"
        bootstrap: dict[str, Any] = {}

        def prepare_reader_packet() -> None:
            f.claim(node)
            bootstrap.update(f.ledger.prepare_packet(node))
            status = f.ledger.next_actions()
            self.assertEqual([node], status["pending_packet_confirmations"])
            self.assertNotIn(verify_node, status["verification_tickets"])

        if when == "admission":
            prepare_reader_packet()
            before = f.ledger.read()
            with self.assertRaisesRegex(Invalid, "outstanding native packet.*inspect-label"):
                f.ledger.verify(verify_node, ticket)
            self.assertEqual(before, f.ledger.read())
        else:
            original = getattr(verification, when)

            def interleave(*args: Any) -> object:
                attempt = f.ledger.read()["nodes"][verify_node]
                self.assertEqual(attempt["status"], "running")
                self.assertEqual(attempt["dispatch_id"], ticket)
                prepare_reader_packet()
                return original(*args)

            with (
                patch.object(verification, when, side_effect=interleave),
                self.assertRaisesRegex(Invalid, "outstanding native packet.*inspect-label"),
            ):
                f.ledger.verify(verify_node, ticket)
            state = f.ledger.read()
            self.assertEqual(state["nodes"][verify_node]["status"], "running")
            self.assertEqual(state["nodes"][verify_node]["dispatch_id"], ticket)
            self.assertNotIn("engine_verification", state["nodes"][verify_node])
            self.assertFalse(
                any(event["event"] == "verification_finished" for event in state["events"])
            )

        self.assertFalse(f.ledger.read().get("executions"))
        meta = {
            key: bootstrap[key]
            for key in (
                "node_id",
                "path",
                "sha256",
                "run_id",
                "dispatch_id",
                "source_hash",
                "revision",
            )
        }
        model = (
            f.ledger.read()["config"]["models"][
                f.ledger.read()["config"]["profiles"]["code-explorer"]["model"]
            ]["id"]
            or "fixture-default"
        )
        f.ledger.bind(node, "explorer", model)
        chunk = f.ledger.read_packet(node, meta, 1, recipient="explorer")
        self.assertGreater(chunk["total"], 1)
        for ordinal in range(2, chunk["total"] + 1):
            chunk = f.ledger.read_packet(node, meta, ordinal, chunk["acknowledgement"])
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "outstanding native packet"):
            f.ledger.verify(verify_node, ticket)
        self.assertEqual(before, f.ledger.read())
        cursor = f.ledger.next_actions()["cursor"]
        f.ledger.confirm_packet(node, meta, chunk["acknowledgement"], chunk["materials"])
        status = f.ledger.next_actions(cursor)
        self.assertEqual([], status["pending_packet_confirmations"])
        self.assertEqual(ticket, status["verification_tickets"][verify_node])
        result = f.ledger.verify(verify_node, ticket)
        self.assertEqual("PASS", result.get("outcome"))
        settled = f.ledger.read()
        self.assertEqual(result, f.ledger.verify(verify_node, ticket))
        self.assertEqual(settled, f.ledger.read())
        self.assertEqual(1, len(settled["executions"]))
        events = [event["event"] for event in settled["events"] if event.get("node") == verify_node]
        for event in (
            "verification_started",
            "check_started",
            "check_process",
            "verification_finished",
        ):
            self.assertEqual(1, events.count(event), event)

    def approval_fixture(
        self, *, sibling: bool = False, downstream: bool = False
    ) -> tuple[Path, Path]:
        f = self.f
        gate_path = f.root / "fixture-gate.yaml"
        gate_path.write_text(
            json.dumps(
                {
                    "gates": [
                        {
                            "id": "verify-fixture",
                            "at": ["implement.verify"],
                            "checks": [
                                {
                                    "id": "baseline",
                                    "level": "final",
                                    "kind": "tests",
                                    "method": "fixture baseline",
                                    "approval_action": "update-baseline",
                                    "approval_path_regex": r"test/goldens/[^/]+[.]txt",
                                    "execution": {
                                        "argv": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; "
                                            "assert Path('test/goldens/label.txt').read_bytes() "
                                            "== Path('candidate.txt').read_bytes(); "
                                            + workflow_fixture.REPORT_FULL_TEST,
                                        ],
                                        "cwd": ".",
                                        "timeout_seconds": 10,
                                        "inputs": ["candidate.txt", "test/goldens/label.txt"],
                                    },
                                }
                            ],
                        }
                    ]
                }
            )
        )
        if downstream:
            gate_data = json.loads(gate_path.read_text())
            checks = gate_data["gates"][0]["checks"]
            for name, dependency in (
                ("post-baseline", "baseline"),
                ("post-final", "post-baseline"),
            ):
                checks.append(
                    {
                        "id": name,
                        "level": "final",
                        "kind": "tests",
                        "method": "Later fixture check",
                        "execution": checks[0]["execution"],
                        "after": [dependency],
                    }
                )
            gate_path.write_text(json.dumps(gate_data))
        gates = json.loads(gate_path.read_text())
        (ordinary,) = f.verification_commands
        ordinary = {
            **ordinary,
            "execution": {**ordinary["execution"], "inputs": ["ordinary-input.txt"]},
        }
        gates["gates"][0]["checks"].insert(0, ordinary)
        gate_path.write_text(json.dumps(gates))
        f.fixture_profile.write_text(f.fixture_policy + "gate_files: [fixture-gate.yaml]\n")
        f.config["_project"] = load_profile(f.fixture_profile)
        f.config["_files"].update(f.config["_project"]["files"])
        task = f.g["tasks"]["label"]
        task["required_checks"] = [
            {**check, "criteria": list(task["acceptance_ids"]) if check["id"] == "behavior" else []}
            for check in required_checks(f.config["_project"]["data"], task, final=True)
        ]
        f.require_fixture_review()
        path = "test/goldens/label.txt"
        target = f.root / path
        target.parent.mkdir(parents=True)
        target.write_text("old")
        candidate = f.root / "candidate.txt"
        candidate.write_text("old" if sibling else "approved")
        (f.root / "ordinary-input.txt").write_text("current")
        if sibling:
            f.g["nodes"].append({**f.g["nodes"][1], "id": "verify-sibling"})
            review = next(n for n in f.g["nodes"] if n["id"] == "review-label")
            review["depends_on"].append("verify-sibling")
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        return target, candidate

    @pytest.mark.level("integration")
    def test_approval_rejects_missing_or_stale_ordinary_receipt_even_when_omitted(self) -> None:
        f = self.f
        self.approval_fixture(downstream=True)
        node = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node]
        failed = f.verify(node)
        self.assertEqual("FAIL", failed["outcome"])
        request = {
            "action": "update-baseline",
            "evidence": "Independent candidate comparison",
            "files": {"test/goldens/label.txt": digest(b"approved")},
            "execution_id": failed["receipts"]["baseline"],
        }
        before = f.ledger.read()
        incomplete = deepcopy(before)
        del incomplete["nodes"][node]["engine_verification"]["receipts"]["behavior"]
        overwrite(f.ledger, incomplete)
        with self.assertRaisesRegex(Invalid, "passing receipts|required check|stale"):
            f.ledger.request_approval(node, ticket, request)
        overwrite(f.ledger, before)
        ordinary = f.root / "ordinary-input.txt"
        ordinary.write_text("changed")
        with self.assertRaisesRegex(Invalid, "invalidated|stale"):
            f.ledger.request_approval(node, ticket, request)
        ordinary.write_text("current")
        approved = f.ledger.request_approval(node, ticket, request)
        current = f.ledger.read()["nodes"][node]
        self.assertEqual(ticket, current["dispatch_id"])
        self.assertEqual(approved, current["engine_approval"])
        self.assertEqual("blocked", current["status"])

    @pytest.mark.level("integration")
    def test_approval_resumes_only_exact_candidate_at_exhausted_budget(self) -> None:
        f = self.f
        target, candidate = self.approval_fixture(sibling=True)
        path = target.relative_to(f.root).as_posix()
        old = f.verify("verify-sibling")
        self.assertEqual("PASS", old["outcome"])
        candidate.write_text("approved")
        node = "verify-label"
        state = f.ledger.read()
        cast(ExecutionPolicy, state["config"]["execution"])["max_repairs"] = 0
        overwrite(f.ledger, state)
        ticket = f.ledger.next_actions()["verification_tickets"][node]
        failed = f.verify(node)
        self.assertEqual("FAIL", failed["outcome"])
        request = {
            "action": "update-baseline",
            "evidence": "Independent candidate comparison",
            "files": {path: digest(b"approved")},
            "execution_id": failed["receipts"]["baseline"],
        }
        with self.assertRaisesRegex(Invalid, "registered action"):
            f.ledger.request_approval(node, ticket, {**request, "action": "unrelated"})
        with self.assertRaisesRegex(Invalid, "outside allowed scope"):
            f.ledger.request_approval(
                node, ticket, {**request, "files": {"lib/example.dart": digest(b"wrong")}}
            )
        approved = f.ledger.request_approval(node, ticket, request)
        state = f.ledger.read()
        owner = f.ledger.next_actions()["verification_approvals"][node]["request"]
        self.assertEqual(approved, owner)
        self.assertEqual({path: digest(candidate.read_bytes())}, owner["files"])
        with self.assertRaisesRegex(Invalid, "owner request|resume-approved"):
            f.ledger.expand_scope("label", [path], "Inspect candidate and target")
        with self.assertRaisesRegex(
            Invalid, "active approval|current technical blocker|resume-approved"
        ):
            f.ledger.retry(node, "tests", "no retry left", "terminal")
        self.assertEqual(state, f.ledger.read())
        self.assertNotIn(path, state["graph"]["tasks"]["label"]["scope"])
        target.write_text("wrong")
        with self.assertRaisesRegex(Invalid, "do not match"):
            f.ledger.resume_approved(node, approved["id"], "user approval")
        target.write_text("approved")
        with self.assertRaisesRegex(Invalid, "current failed|current approval"):
            f.ledger.resume_approved(node, "stale", "user approval")
        f.ledger.resume_approved(node, approved["id"], "user approval")
        with self.assertRaisesRegex(Invalid, "current approval"):
            f.ledger.resume_approved(node, approved["id"], "replay")
        resumed = f.ledger.read()
        self.assertEqual({}, resumed["counters"])
        for key in (node, "accept-label", "verify-sibling"):
            self.assertEqual("pending", resumed["nodes"][key]["status"])
        self.assertEqual(state["revision"] + 1, resumed["revision"])
        self.assertIn(path, resumed["graph"]["tasks"]["label"]["scope"])
        fresh = f.verify(node)
        peer = f.verify("verify-sibling")
        self.assertEqual("PASS", fresh["outcome"])
        self.assertEqual("PASS", peer["outcome"])
        self.assertNotEqual(failed["receipts"]["baseline"], fresh["receipts"]["baseline"])
        self.assertNotEqual(old["receipts"]["baseline"], peer["receipts"]["baseline"])
        f.start("review-label", "independent-judge")
        f.ledger.finish("review-label", f.report("review-label", verdict="APPROVE"))
        f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_claimed_green_without_execution_is_rejected(self) -> None:
        f = self.ready()
        with self.assertRaisesRegex(Invalid, "Use workflow verify"):
            f.claim("verify-label")
        with self.assertRaises(Invalid):
            f.ledger.finish("verify-label", {"outcome": "PASS", "summary": "claimed green"})
        self.assertFalse(f.ledger.read().get("executions"))
        self.assertFalse(f.ledger.next_actions()["acceptance"])

    @pytest.mark.level("integration")
    def test_stored_green_must_match_its_own_result_and_error(self) -> None:
        f = self.ready()
        result = self.engine_result()
        self.assertEqual(result["result"], "PASS")
        for change in ("verdict", "error"):
            with self.subTest(change=change):
                state = f.ledger.read()
                record = state["executions"][result["execution_id"]]
                if change == "verdict":
                    record["result"]["result"] = "FAIL"
                else:
                    record["error"] = "Files changed during check"
                with self.assertRaisesRegex(Invalid, "verdict"):
                    check_receipts(
                        f.root,
                        state,
                        "verify-label",
                        [record["result"]],
                        complete=False,
                        engine=True,
                    )

    @pytest.mark.level("integration")
    def test_terminal_evidence_must_match_the_registered_command(self) -> None:
        f = self.ready()
        original = self.engine_result()
        for field, value in (
            ("id", "unassigned"),
            ("command", ["different-command"]),
            ("evidence", "different.log"),
            ("method", "unregistered method"),
        ):
            with self.subTest(field=field):
                state = f.ledger.read()
                node = next(n for n in state["graph"]["nodes"] if n["id"] == "verify-label")
                record = state["executions"][original["execution_id"]]
                record["result"] = cast(CommandResult, {**original, field: value})
                evidence = engine_evidence(f.ledger, state, node, {})
                self.assertEqual("BLOCKED", evidence["outcome"])
                self.assertIn("behavior", evidence["blockers"])
                self.assertNotIn("behavior", evidence["receipts"])
                with self.assertRaises(Invalid):
                    check_receipts(
                        f.root, state, node["id"], [record["result"]], complete=False, engine=True
                    )

    @pytest.mark.level("integration")
    def test_real_nonzero_cannot_be_relabelled_green(self) -> None:
        f = self.ready("print('failure'); raise SystemExit(7)")
        result = self.engine_result()
        self.assertEqual(("FAIL", 7), (result["result"], result["exit_code"]))
        before = f.ledger.read()
        forged: CommandResult = {**result, "result": "PASS", "exit_code": 0}
        with self.assertRaisesRegex(Invalid, "result changed|not passed"):
            check_receipts(f.root, before, "verify-label", [forged], complete=False, engine=True)
        self.assertEqual(before, f.ledger.read())
        self.assertEqual("blocked", before["nodes"]["verify-label"]["status"])
        record = before["executions"][result["execution_id"]]
        for missing in (None, -9):
            record["result"]["exit_code"] = missing
            with self.assertRaisesRegex(Invalid, "normal exit"):
                check_output(f.root, before, record)

    @pytest.mark.level("integration")
    @unittest.skipUnless(os.name == "posix", "POSIX signal exit code")
    def test_signalled_check_does_not_authorize_product_repair(self) -> None:
        f = self.ready("import signal; signal.raise_signal(signal.SIGKILL)")
        result = self.engine_result()
        self.assertEqual(-signal.SIGKILL, result["exit_code"])
        self.assertEqual("BLOCKED", result["result"])
        self.assertIn("normal exit", result.get("reason", ""))
        self.assertIn("process_facts", f.ledger.read()["executions"][result["execution_id"]])
        state = f.ledger.read()
        self.assertEqual(state["nodes"]["verify-label"]["status"], "blocked")
        self.assertNotIn("verify-label", f.ledger.next_actions()["verification_repairs"])

    @pytest.mark.level("integration")
    def test_timeout_is_blocked_and_log_survives(self) -> None:
        f = self.ready(
            "import time; print('started', flush=True); time.sleep(30)", timeout_seconds=1
        )
        result = self.engine_result()
        self.assertEqual("BLOCKED", result["result"])
        record = f.ledger.read()["executions"][result["execution_id"]]
        self.assertRegex(record["error"] or "", r"TimeoutExpired|timed out")
        self.assertEqual(record["error"], result.get("reason"))
        self.assertIsNone(result["exit_code"])
        self.assertIn("started", (f.root / result["evidence"]).read_text())
        self.assertEqual("blocked", f.ledger.read()["nodes"]["verify-label"]["status"])

    @pytest.mark.level("integration")
    def test_missing_binary_is_blocked(self) -> None:
        f = self.f
        (registered,) = f.verification_commands
        f.register_checks(
            {
                **registered,
                "execution": {**registered["execution"], "argv": ["missing-ofl-test-executable"]},
            }
        )
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        result = self.engine_result()
        self.assertEqual("BLOCKED", result["result"])
        self.assertIsNone(result["exit_code"])
        rid = result["execution_id"]
        recorded = f.ledger.read()["executions"][rid]["error"]
        self.assertIn("missing-ofl-test-executable", recorded or "")
        self.assertEqual(recorded, result.get("reason"))
        for action, expected in [("results", [result]), ("reconcile", result)]:
            reply = subprocess.run(
                [*CLI, "checks", "--workspace", str(f.root), action, rid, "--json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=CLI_TIMEOUT,
            )
            self.assertEqual(0, reply.returncode, reply.stderr)
            self.assertEqual(expected, json.loads(reply.stdout)["result"])
        state = f.ledger.read()
        self.assertEqual([rid], list(state["executions"]))
        record = state["executions"][rid]
        record["result"].pop("reason")
        check_output(f.root, state, record)
        record["result"]["reason"] = "Different cause"
        with self.assertRaisesRegex(Invalid, "block reason"):
            check_output(f.root, state, record)

    @pytest.mark.level("integration")
    def test_modified_result_or_log_rejected(self) -> None:
        f = self.ready()
        result = self.engine_result()
        self.assertNotIn("reason", result)
        for key, value in [("command", ["true"]), ("cwd", "lib"), ("evidence", "other.log")]:
            with self.subTest(key=key), self.assertRaises(Invalid):
                check_receipts(
                    f.root,
                    f.ledger.read(),
                    "verify-label",
                    [cast(CommandResult, {**result, key: value})],
                    complete=False,
                    engine=True,
                )
        (f.root / result["evidence"]).write_text("rewritten")
        with self.assertRaisesRegex(Invalid, "output missing or changed"):
            check_receipts(
                f.root, f.ledger.read(), "verify-label", [result], complete=False, engine=True
            )

    @pytest.mark.level("integration")
    def test_accept_rechecks_log_after_finish(self) -> None:
        f = self.ready()
        result = self.engine_result()
        (f.root / result["evidence"]).unlink()
        with self.assertRaisesRegex(Invalid, "stale engine verification"):
            f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_latest_attempt_cannot_be_hidden_by_earlier_pass(self) -> None:
        f = self.ready(
            "from pathlib import Path; assert not Path('fail.flag').exists()",
            inputs=["fail.flag"],
        )
        first = self.engine_result()
        self.assertEqual("PASS", first["result"])
        f.ledger.retry("write-label", "tests", "Changed candidate", "Author returned")
        f.start("write-label")
        (f.root / "fail.flag").touch()
        f.ledger.finish("write-label", f.report("write-label"))
        latest = self.engine_result()
        self.assertEqual("FAIL", latest["result"])
        self.assertNotEqual(first["execution_id"], latest["execution_id"])
        with self.assertRaisesRegex(Invalid, "stale|mismatched"):
            check_receipts(
                f.root, f.ledger.read(), "verify-label", [first], complete=False, engine=True
            )

    @pytest.mark.level("integration")
    def test_command_cannot_change_inputs(self) -> None:
        f = self.ready("from pathlib import Path; Path('lib/example.dart').write_text('changed')")
        candidate = f.root / "lib/example.dart"
        before = candidate.read_bytes()
        result = self.engine_result()
        if sys.platform == "darwin":
            assert result["result"] == "FAIL"
            self.assertEqual(1, result["exit_code"])
            self.assertRegex((f.root / result["evidence"]).read_text(), "PermissionError")
            self.assertEqual(before, candidate.read_bytes())
        else:
            self.assertEqual(("BLOCKED", 0), (result["result"], result["exit_code"]))
            self.assertEqual("changed", candidate.read_text())

    @pytest.mark.level("integration")
    def test_additional_input_drift_invalidates_result(self) -> None:
        (self.f.root / "tooling.json").write_text("v1")
        f = self.ready(inputs=["tooling.json"])
        result = self.engine_result()
        (f.root / "tooling.json").write_text("v2")
        with self.assertRaisesRegex(Invalid, "invalidated"):
            check_receipts(
                f.root, f.ledger.read(), "verify-label", [result], complete=False, engine=True
            )

    @pytest.mark.level("integration")
    def test_unreserved_writer_cannot_launch_command(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        with self.assertRaisesRegex(Invalid, "reservation"):
            f.ledger.run_check("write-label", "behavior")

    @pytest.mark.level("integration")
    def test_in_progress_receipt_blocks_repeat_and_success(self) -> None:
        f = self.ready(
            "from pathlib import Path\nimport time\nprint('ready', flush=True)\n"
            "while not Path('release-check').exists(): time.sleep(0.02)\n",
            timeout_seconds=30,
        )
        node = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node]
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(f.ledger.verify, node, ticket)
            try:
                self.wait_for_output("behavior", "ready")
                with patch.object(
                    command_worker, "launch", side_effect=AssertionError("duplicate")
                ):
                    self.assertEqual("RUNNING", Ledger(f.root).verify(node, ticket).get("result"))
                self.assertFalse(f.ledger.next_actions()["acceptance"])
                self.assertEqual(1, len(f.ledger.read()["executions"]))
            finally:
                (f.root / "release-check").touch()
            self.assertEqual("PASS", running.result(timeout=30).get("outcome"))
        self.assertEqual(1, len(f.ledger.read()["executions"]))

    @pytest.mark.level("integration")
    def test_stale_dispatch_receipt_rejected(self) -> None:
        f = self.ready()
        node = "verify-label"
        first_ticket = f.ledger.next_actions()["verification_tickets"][node]
        with patch.object(command_worker, "launch", side_effect=OSError("tool unavailable")):
            self.assertEqual("BLOCKED", f.verify()["outcome"])
        blocked = f.ledger.read()
        result = blocked["nodes"][node]["engine_verification"]
        f.ledger.retry(
            node,
            "recovery",
            "Tool restored",
            graph_identity(result),
            expected_dispatch=first_ticket,
        )
        with self.assertRaisesRegex(Invalid, "stale verification ticket"):
            f.ledger.verify(node, first_ticket)
        self.assertEqual("PASS", f.verify()["outcome"])
        self.assertEqual(2, len(f.ledger.read()["executions"]))

    @pytest.mark.level("integration")
    def test_ledger_lock_prevents_overlapping_mutations(self) -> None:
        import threading
        from concurrent.futures import TimeoutError as FutureTimeout

        f = self.ready()
        node = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node]
        entered = threading.Event()

        def verify() -> Any:
            entered.set()
            return Ledger(f.root).verify(node, ticket)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with f.ledger.locked():
                pending = pool.submit(verify)
                self.assertTrue(entered.wait(5))
                with self.assertRaises(FutureTimeout):
                    pending.result(timeout=0.1)
                self.assertFalse(f.ledger.read().get("executions"))
            self.assertEqual("PASS", pending.result(timeout=10)["outcome"])

    @pytest.mark.level("integration")
    def test_interrupted_coordinator_leaves_reconcilable_actual_result(self) -> None:
        from factory.runtime.transitions import checks

        f = self.ready()
        node = "verify-label"
        ticket = f.ledger.next_actions()["verification_tickets"][node]
        with (
            patch.object(checks, "reconcile_check", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            f.ledger.verify(node, ticket)
        state = f.ledger.read()
        (execution_id,) = state["executions"]
        self.assertEqual("RUNNING", state["executions"][execution_id]["status"])
        with self.assertRaisesRegex(Invalid, "Unresolved project commands"):
            f.ledger.archive("cancelled", "test")
        reopened = Ledger(f.root)
        result = reopened.verify(node, ticket)
        self.assertEqual("PASS", result.get("outcome"))
        self.assertEqual(result, reopened.verify(node, ticket))
        self.assertEqual(1, len(reopened.read()["executions"]))

    @pytest.mark.level("integration")
    def test_source_path_change_during_command_keeps_accepted_source(self) -> None:
        (self.f.root / "request.md").write_text("original request")
        self.f.g["sources"]["request"].pop("text")
        self.f.g["sources"]["request"]["path"] = "request.md"
        f = self.ready(
            "from pathlib import Path; Path('request.md').write_text('changed')",
            inputs=["request.md"],
        )
        result = self.engine_result()
        if sys.platform == "darwin":
            self.assertEqual("FAIL", result["result"])
            self.assertEqual("original request", (f.root / "request.md").read_text())
        else:
            self.assertEqual(("BLOCKED", 0), (result["result"], result["exit_code"]))
            self.assertEqual("changed", (f.root / "request.md").read_text())
        self.assertEqual(
            "original request", f.ledger.read()["graph"]["sources"]["request"]["snapshot"]
        )

    @pytest.mark.level("integration")
    def test_unsafe_cwd_rejected_before_command(self) -> None:
        self.f.g["tasks"]["label"]["required_checks"][0]["execution"]["cwd"] = "../outside"
        with self.assertRaisesRegex(Invalid, "Unsafe path|missing/changed mandatory check"):
            self.f.init()
        self.assertFalse(self.f.ledger.runs.has_current(self.f.root))


if __name__ == "__main__":
    unittest.main()
