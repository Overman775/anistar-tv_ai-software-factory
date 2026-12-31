"""Regressions for reconciliation, historical scope and durable command ownership."""

from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pytest

from factory.database.sqlite import workflow_db
from factory.project.contracts import ProjectCommand
from factory.project.profile_io import load_profile
from factory.runtime import command_worker, verification
from factory.runtime.contracts import CommandResult, EngineVerification, PendingCheck, State
from factory.runtime.history import report_history
from factory.runtime.scheduling import escalation
from factory.runtime.transitions import checks
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests import CLI
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite


@pytest.mark.level("integration")
class RetroTransitionsTests(TestCase):
    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup, programmatic=True)

    def test_next_actions_acknowledges_exact_dispatch_and_preserves_pause(self) -> None:
        f = self.f
        f.init()
        first = f.ledger.next_actions()
        self.assertEqual(["write-label"], first["runnable"])
        self.assertTrue(f.ledger.next_actions(first["cursor"])["unchanged"])
        f.ledger.set_paused("User stopped")
        self.assertEqual([], f.ledger.next_actions()["runnable"])
        with self.assertRaisesRegex(Invalid, "paused"):
            f.claim("write-label")
        resumed = Ledger(f.root)
        self.assertEqual("User stopped", resumed.next_actions()["pause_reason"])
        resumed.set_paused(None)
        f.start("write-label")
        self.assertEqual("running", resumed.next_actions()["dispatches"]["write-label"]["status"])
        f.ledger.unknown("write-label", "lost host response")
        self.assertIn("Reconcile actual", resumed.next_actions()["blockers"]["write-label"])
        f.ledger.resolve("write-label", "running", "host returned")
        f.ledger.finish("write-label", f.report("write-label"))
        returned = Ledger(f.root).next_actions()
        result = returned["results"]["write-label"]
        self.assertEqual("PASS", result["outcome"])
        self.assertEqual({"verify-label"}, set(returned["verification_tickets"]))
        self.assertNotIn("verify-label", returned["assignment_tickets"])
        with self.assertRaisesRegex(Invalid, "stale"):
            resumed.acknowledge_result("write-label", "old")
        resumed.acknowledge_result("write-label", result["dispatch_id"])
        state = resumed.read()
        resumed.acknowledge_result("write-label", result["dispatch_id"])
        self.assertEqual(state, resumed.read())
        self.assertEqual({}, resumed.next_actions()["results"])
        self.assertEqual("PASS", f.verify()["outcome"])
        self.assertEqual(["accept-label"], resumed.next_actions()["acceptance"])
        resumed.accept("accept-label")
        self.assertTrue(resumed.next_actions()["completion_eligible"])

    def test_next_checks_config_once_and_detects_drift_on_next_call(self) -> None:
        from factory.runtime import workflow_config

        f = self.f
        policy_file = f.root / "policy.yaml"
        policy_file.write_text("policy: before\n")
        from factory.runtime.workflow_core import digest

        f.config["_files"][str(policy_file)] = digest(policy_file.read_bytes())
        f.init()
        with patch(
            "factory.runtime.workflow_query.check_config", wraps=workflow_config.check_config
        ) as check:
            result = f.ledger.next_actions()
            self.assertEqual(1, check.call_count)
        self.assertEqual("Unfinished nodes", result["blockers"]["completion"])
        policy_file.write_text("policy: changed\n")
        result = f.ledger.next_actions()
        self.assertIn("run", result["blockers"])
        self.assertFalse(result["completion_eligible"])

    def test_additive_scope_requires_current_verification_and_keeps_original_report(self) -> None:
        f = self.f
        f.g["agents"]["author"] = {"role": "implementer", "profile": "middle-implementer"}
        f.config["_defaults"]["implementer"] = "middle-implementer"
        f.require_fixture_review()
        execute = (
            "from pathlib import Path\n"
            "if not Path('behavior-dependency.txt').is_file(): raise SystemExit(3)"
        )
        self.register_behavior(execute)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        original = f.verify()
        self.assertEqual("FAIL", original["outcome"])
        state = f.ledger.read()
        original_id = original["receipts"]["behavior"]
        historical = state["executions"][original_id]
        self.assertEqual(3, historical["result"]["exit_code"])
        (f.root / "behavior-dependency.txt").write_text("current behavior")
        f.ledger.expand_scope(
            "label", ["behavior-dependency.txt"], "Reproduce with relevant dependency"
        )
        current = f.ledger.read()
        self.assertEqual("pending", current["nodes"]["verify-label"]["status"])
        self.assertEqual({}, current["counters"])
        f.ledger.expand_scope("label", ["behavior-dependency.txt"], "Repeated scope")
        self.assertEqual(current, f.ledger.read())
        correction = {
            "author_dispatch_id": state["nodes"]["write-label"]["dispatch_id"],
            "evidence_node": "verify-label",
            "evidence_dispatch_id": historical["dispatch_id"],
            "cause": "tests",
            "kind": "quality",
            "reason": "old failure",
            "terminal_evidence": "terminal",
            "handoff": "replay",
        }
        with self.assertRaisesRegex(Invalid, "Engine correction needs current confirmed evidence"):
            f.ledger.correct("write-label", correction)
        fresh = f.verify()
        self.assertEqual("PASS", fresh["outcome"])
        receipt = f.ledger.read()["executions"][fresh["receipts"]["behavior"]]
        self.assertEqual(0, receipt["result"]["exit_code"])
        self.assertNotEqual(historical["dispatch_id"], receipt["dispatch_id"])
        self.assertEqual(historical["source_hash"], receipt["source_hash"])
        self.assertIn("behavior-dependency.txt", receipt["input_scope"])
        self.assertEqual(historical, f.ledger.read()["executions"][original_id])
        resolved = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Engine correction needs current confirmed evidence"):
            f.ledger.correct("write-label", correction)
        self.assertEqual(resolved, f.ledger.read())
        self.assertEqual(state["counters"], resolved["counters"])
        self.assertEqual("middle-implementer", resolved["nodes"]["write-label"]["profile"])

        f.start("review-label", "fixture-judge")
        f.ledger.finish("review-label", f.report("review-label", verdict="APPROVE"))
        f.ledger.accept("accept-label")
        f.ledger.archive("completed", "Fresh verification accepted expanded scope")
        f.ledger.clean()
        self.assertFalse((f.root / historical["output"]).exists())
        self.assertGreater(f.ledger.history.verify_history(f.root, state["run_id"], bind=False), 0)

    def test_report_history_checks_raw_bytes_before_parsing_shape(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        ref = f.ledger.read()["nodes"]["write-label"]["report_ref"]
        with workflow_db.database(f.root) as db:
            original = db.execute(
                "SELECT body FROM artifact_blobs WHERE sha256=?", (ref["sha256"],)
            ).fetchone()[0]
            db.execute(
                "UPDATE artifact_blobs SET body=? WHERE sha256=?", (original + b" ", ref["sha256"])
            )
        with self.assertRaisesRegex(Invalid, "digest mismatch"):
            report_history.read(f.root, ref)
        with workflow_db.database(f.root) as db:
            db.execute("UPDATE artifact_blobs SET body=? WHERE sha256=?", (original, ref["sha256"]))
        self.assertEqual("PASS", report_history.read(f.root, ref)["report"]["outcome"])

    def register_behavior(
        self, command: str, timeout: int = 10, *, inputs: list[str] | None = None
    ) -> None:
        self.f.register_checks(
            {
                "id": "behavior",
                "kind": "tests",
                "level": "slice",
                "method": "Check the declared fixture behavior",
                "execution": {
                    "argv": [
                        sys.executable,
                        "-c",
                        command + "\n" + workflow_fixture.REPORT_FULL_TEST,
                    ],
                    "cwd": ".",
                    "timeout_seconds": timeout,
                    "inputs": inputs or [],
                },
            }
        )

    def ready_check(self, command: str, timeout: int = 10) -> None:
        f = self.f
        self.register_behavior(command, timeout)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        ticket = f.ledger.next_actions()["verification_tickets"]["verify-label"]
        state = f.ledger.read()
        state["nodes"]["verify-label"] = {"status": "running", "attempt": 1, "dispatch_id": ticket}
        f.ledger.save(state, "verification_started", node="verify-label", dispatch_id=ticket)

    def run_behavior(self, ledger: Ledger | None = None) -> CommandResult | PendingCheck:
        current = ledger or self.f.ledger
        command = verification.prepare(current, "verify-label", "behavior")
        return verification.execute(current, command)

    def test_unstarted_intent_is_durable_and_requires_explicit_abandonment(self) -> None:
        self.ready_check("raise AssertionError('must not run')")
        f = self.f
        with (
            patch.object(command_worker, "launch", side_effect=RuntimeError("crash before spawn")),
            self.assertRaisesRegex(RuntimeError, "crash before spawn"),
        ):
            self.run_behavior()
        pending = self.run_behavior(Ledger(f.root))
        self.assertEqual("RUNNING", pending["result"])
        rid = pending["execution_id"]
        self.assertFalse(f.ledger.next_actions()["commands"][rid]["owner_registered"])
        self.assertEqual(pending, self.run_behavior(Ledger(f.root)))
        self.assertEqual("BLOCKED", f.ledger.reconcile_check(rid, abandon_unstarted=True)["result"])
        self.assertNotIn(rid, f.ledger.next_actions()["commands"])

    @skipUnless(os.name == "posix", "POSIX process group fixture")
    def test_timeout_terminates_grandchild_before_releasing_command_resource(self) -> None:
        f = self.f
        owner = "timeout-resource-observer"
        grandchild = "import os, time; print(f'PID:{os.getpid()}', flush=True); time.sleep(30)"
        self.ready_check(
            "import subprocess, sys; "
            f"subprocess.run([sys.executable, '-c', {grandchild!r}], check=True)",
            timeout=2,
        )
        observer_ready = Event()
        with ThreadPoolExecutor(max_workers=1) as workers:
            observation = workers.submit(self.observe_timeout_resource, owner, observer_ready)
            self.assertTrue(observer_ready.wait(5), "Resource observer did not start")
            result = self.run_behavior()
            observation.result(timeout=8)

        deadline = time.monotonic() + 4
        while result["result"] == "RUNNING" and time.monotonic() < deadline:
            time.sleep(0.02)
            result = f.ledger.reconcile_check(result["execution_id"])
        self.assertEqual("BLOCKED", result["result"])
        assert result["result"] != "RUNNING"
        self.assertIsNone(result["exit_code"])
        receipt = f.ledger.read()["executions"][result["execution_id"]]
        self.assertRegex(receipt.get("error") or "", r"^TimeoutExpired(?::|$)")

    def child_from_log(self, deadline: float) -> int:
        f = self.f
        while time.monotonic() < deadline:
            for record in f.ledger.active_commands(f.ledger.read()).values():
                path = f.root / record["output"]
                if path.is_file():
                    for line in path.read_text().splitlines():
                        if line.startswith("PID:") and line[4:].isdigit():
                            return int(line[4:])
            time.sleep(0.01)
        self.fail("The real subprocess did not emit a child PID")

    @staticmethod
    def child_running(pid: int) -> bool:
        response = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            text=True,
            capture_output=True,
            check=False,
            timeout=2,
        )
        status = response.stdout.strip()
        return response.returncode == 0 and bool(status) and not status.startswith("Z")

    def observe_timeout_resource(self, owner: str, ready: Event) -> None:
        deadline = time.monotonic() + 8
        ready.set()
        child = self.child_from_log(deadline)
        self.assertTrue(self.child_running(child), "Grandchild died before observation")
        with self.assertRaisesRegex(Invalid, "Ledger locked"):
            with command_worker.project_check_resource(self.f.root, owner):
                self.fail("project-checks was free while the grandchild was alive")
        while time.monotonic() < deadline:
            try:
                with command_worker.project_check_resource(self.f.root, owner):
                    self.assertFalse(
                        self.child_running(child), "Released while grandchild was alive"
                    )
                    return
            except Invalid as exc:
                if not str(exc).startswith(
                    ("Ledger locked;", "project-checks has an unresolved owner;")
                ):
                    raise
            time.sleep(0.01)
        self.fail("project-checks did not admit an observer before the deadline")

    @skipUnless(os.name == "posix", "POSIX process group fixture")
    def test_surviving_child_after_supervisor_death_retains_resource(self) -> None:
        f = self.f
        self.ready_check("import os, time; print(f'PID:{os.getpid()}', flush=True); time.sleep(30)")
        runner = subprocess.Popen(
            [
                *CLI,
                "workflow",
                "--workspace",
                str(f.root),
                "verify",
                "verify-label",
                "--ticket",
                f.ledger.read()["nodes"]["verify-label"]["dispatch_id"],
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(runner.communicate, timeout=10)
        child = self.child_from_log(time.monotonic() + 10)
        self.assertTrue(self.child_running(child))
        state = f.ledger.read()
        [rid] = state["executions"]
        record = state["executions"][rid]
        owner = record["owner"]
        group = owner["process_group"]
        self.addCleanup(self.kill_group, group)
        os.kill(group, signal.SIGKILL)
        runner.communicate(timeout=10)
        self.assertTrue(self.child_running(child))
        self.assertEqual("RUNNING", f.ledger.reconcile_check(rid)["result"])
        changed_tz = "UTC0" if os.environ.get("TZ") != "UTC0" else "GMT0"
        with (
            patch.dict(os.environ, {"TZ": changed_tz}),
            self.assertRaisesRegex(Invalid, "Verification environment changed"),
        ):
            self.run_behavior()
        self.assertEqual([rid], list(f.ledger.active_commands(f.ledger.read())))
        with self.assertRaisesRegex(Invalid, "Unresolved project commands"):
            f.ledger.archive("cancelled", "attempt")
        self.kill_group(group)
        result = f.ledger.reconcile_check(rid)
        deadline = time.monotonic() + 5
        while result["result"] == "RUNNING" and time.monotonic() < deadline:
            time.sleep(0.03)
            result = f.ledger.reconcile_check(rid)
        self.assertEqual("BLOCKED", result["result"])
        assert result["result"] != "RUNNING"
        self.assertIsNone(result["exit_code"])

    @staticmethod
    def kill_group(group: int) -> None:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_late_result_is_retained_against_original_dispatch(self) -> None:
        f = self.f
        self.ready_check("print('actual exit')")
        # Interrupt the result transaction while it persists the check output.
        with patch.object(workflow_db, "put", side_effect=OSError("result commit interrupted")):
            with self.assertRaisesRegex(OSError, "result commit interrupted"):
                self.run_behavior()
        state = f.ledger.read()
        [rid] = state["executions"]
        self.assertEqual("RUNNING", state["executions"][rid]["status"])
        old = state["executions"][rid]["dispatch_id"]
        state["nodes"]["verify-label"]["dispatch_id"] = "replacement"
        overwrite(f.ledger, state)
        result = Ledger(f.root).reconcile_check(rid)
        assert result["result"] != "RUNNING"
        self.assertEqual(("BLOCKED", 0), (result["result"], result["exit_code"]))
        self.assertEqual(old, f.ledger.read()["executions"][rid]["dispatch_id"])
        self.assertEqual("replacement", f.ledger.read()["nodes"]["verify-label"]["dispatch_id"])

    def composite_policy(
        self, selection: str, exit_code: int = 0, *, extra_stages: bool = False
    ) -> None:
        f = self.f
        payload = (
            "import json, platform, sys; "
            "print('FACTORY_CHECK_RUNTIME ' + json.dumps("
            "{'python': platform.python_version(), 'executable': sys.executable})); "
            f"print('FACTORY_TEST_SELECTION ' + {selection!r}); raise SystemExit({exit_code})"
        )
        tests: ProjectCommand = {
            "id": "actual-tests",
            "level": "final",
            "kind": "tests",
            "method": "Full fixture suite",
            "execution": {
                "cwd": ".",
                "argv": [sys.executable, "-c", payload],
                "timeout_seconds": 10,
                "mode": "full",
            },
        }
        aggregate: ProjectCommand = {
            "id": "aggregate",
            "level": "final",
            "kind": "tests",
            "method": "Registered fixture stages",
            "execution": {
                "cwd": ".",
                "argv": [],
                "timeout_seconds": 10,
                "stages": ["preflight", "actual-tests", "skipped"]
                if extra_stages
                else ["actual-tests"],
            },
        }
        registered = [*f.verification_commands, tests, aggregate]
        if extra_stages:
            preflight: ProjectCommand = {
                **tests,
                "id": "preflight",
                "kind": "static",
                "execution": {
                    "cwd": ".",
                    "argv": [sys.executable, "-c", "pass"],
                    "timeout_seconds": 10,
                    "mode": "full",
                },
            }
            skipped: ProjectCommand = {**preflight, "id": "skipped"}
            registered[1:1] = [preflight, skipped]
        f.register_checks(*registered)
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))

    def test_composite_receipts_satisfy_full_assignment_without_duplicate_runs(self) -> None:
        f = self.f
        self.composite_policy('{"mode":"full","selected":3,"completed":3}')
        result = f.verify()
        self.assertEqual("PASS", result["outcome"])
        self.assertEqual({"behavior", "aggregate", "actual-tests"}, set(result["receipts"]))
        parent, child = f.ledger.check_results(result["receipts"]["aggregate"])
        self.assertEqual(result["receipts"]["actual-tests"], child["execution_id"])
        self.assertNotIn("reported_runtime", parent)
        runtime = child["reported_runtime"]
        self.assertEqual(platform.python_version(), runtime["python"])
        self.assertEqual(os.path.realpath(sys.executable), os.path.realpath(runtime["executable"]))
        state = f.ledger.read()
        self.assertEqual(
            result, f.ledger.verify("verify-label", state["nodes"]["verify-label"]["dispatch_id"])
        )
        self.assertEqual(3, len(f.ledger.read()["executions"]))

    def assess_receipts(self, state: State) -> EngineVerification:
        node = next(item for item in state["graph"]["nodes"] if item["id"] == "verify-label")
        return checks.engine_evidence(self.f.ledger, state, node, {})

    def test_composite_replay_requires_child_and_current_inputs(self) -> None:
        f = self.f
        self.composite_policy('{"mode":"full","selected":3,"completed":3}')
        result = f.verify()
        original = f.ledger.read()
        child_id = result["receipts"]["actual-tests"]
        child = original["executions"][child_id]
        missing = deepcopy(original)
        del missing["executions"][child_id]
        self.assertEqual(
            "Missing command receipt", self.assess_receipts(missing)["blockers"]["actual-tests"]
        )
        path = f.root / next(iter(child["input_scope"]))
        contents = path.read_bytes()
        path.write_bytes(contents + b"changed")
        self.assertEqual("BLOCKED", self.assess_receipts(original)["outcome"])
        path.write_bytes(contents)
        self.assertEqual(result, self.assess_receipts(original))

    def test_composite_refuses_ambiguous_standalone_and_child_receipts(self) -> None:
        f = self.f
        self.composite_policy('{"mode":"full","selected":3,"completed":3}')
        result = f.verify()
        state = f.ledger.read()
        child_id = result["receipts"]["actual-tests"]
        standalone = deepcopy(state["executions"][child_id])
        standalone.pop("composite_parent")
        state["executions"]["later-standalone"] = standalone
        projected = self.assess_receipts(state)
        self.assertEqual("BLOCKED", projected["outcome"])
        self.assertEqual("Ambiguous command receipts", projected["blockers"]["actual-tests"])
        self.assertNotIn("actual-tests", projected["receipts"])

    def test_failed_composite_includes_earlier_pass_and_skips_later_stage(self) -> None:
        f = self.f
        self.composite_policy(
            '{"mode":"full","selected":3,"completed":3}', exit_code=3, extra_stages=True
        )
        result = f.verify()
        self.assertEqual("FAIL", result["outcome"])
        records = f.ledger.check_results(result["receipts"]["aggregate"])
        self.assertEqual(["FAIL", "PASS", "FAIL"], [record["result"] for record in records])
        self.assertNotIn("skipped", result["receipts"])
        self.assertIn("skipped", result["blockers"])
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            f.ledger.accept("accept-label")

    def test_failed_composite_child_preserves_and_checks_provenance(self) -> None:
        f = self.f
        self.composite_policy('{"mode":"full","selected":3,"completed":3}', exit_code=3)
        result = f.verify()
        self.assertEqual("FAIL", result["outcome"])
        parent, child = f.ledger.check_results(result["receipts"]["aggregate"])
        self.assertEqual(("FAIL", 3), (parent["result"], parent["exit_code"]))
        self.assertEqual(("FAIL", 3), (child["result"], child["exit_code"]))
        original = f.ledger.read()
        node = next(n for n in original["graph"]["nodes"] if n["id"] == "verify-label")
        self.assertEqual(result, f.ledger.check_engine_failure(original, node))
        engine = original["nodes"]["verify-label"]["engine_verification"]
        for order in (("aggregate", "actual-tests"), ("actual-tests", "aggregate")):
            with self.subTest(order=order):
                first = {key: result["receipts"][key] for key in order}
                engine["receipts"] = {**first, **result["receipts"]}
                route = escalation.engine_repair(original, node)
                assert route is not None
                self.assertIn("actual-tests", route[1]["handoff"])
                self.assertIn(child["evidence"], route[1]["handoff"])
        engine["receipts"] = result["receipts"]
        for field in ("dispatch_id", "composite_parent"):
            altered = deepcopy(original)
            altered["executions"][child["execution_id"]][field] = "foreign"
            with self.subTest(field=field), self.assertRaises(Invalid):
                f.ledger.check_engine_failure(altered, node)
        output = f.root / child["evidence"]
        contents = output.read_bytes()
        output.write_bytes(contents + b"modified")
        with self.assertRaises(Invalid):
            f.ledger.check_engine_failure(original, node)
        output.write_bytes(contents)
        f.ledger.archive("cancelled", "Retain the verified failure evidence")
        f.ledger.clean()
        self.assertGreater(
            f.ledger.history.verify_history(f.root, original["run_id"], bind=False), 0
        )

    def test_composite_rejects_filtered_stage_even_with_zero_exit(self) -> None:
        self.composite_policy('{"mode":"filtered","selected":3,"completed":3}')
        f = self.f
        result = f.verify()
        self.assertEqual("BLOCKED", result["outcome"])
        parent, child = f.ledger.check_results(result["receipts"]["aggregate"])
        self.assertEqual(("BLOCKED", 0), (parent["result"], parent["exit_code"]))
        self.assertEqual("BLOCKED", child["result"])
        self.assertFalse(f.ledger.next_actions()["acceptance"])

    def generator_setup(
        self, extra_write: bool, *, register: bool = True, initialize: bool = True
    ) -> None:
        f = self.f
        task = f.g["tasks"]["label"]
        task["scope"].append("generated.txt")
        self.register_behavior(
            "from pathlib import Path; assert Path('generated.txt').read_text() == 'after'",
            inputs=["generated.txt"],
        )
        (f.root / "generated.txt").write_text("before")
        (f.root / "generator-input.txt").write_text("input")
        code = "from pathlib import Path; "
        if extra_write:
            code += "Path('generator-input.txt').write_text('forbidden'); "
        code += "Path('generated.txt').write_text('after')"
        task["required_checks"].append(
            {
                "id": "generate",
                "category": "project",
                "kind": "codegen",
                "criteria": [],
                "method": "Generate exact declared file",
                "execution": {
                    "argv": [sys.executable, "-c", code],
                    "cwd": ".",
                    "timeout_seconds": 10,
                    "outputs": ["generated.txt"],
                    "inputs": ["generator-input.txt"],
                },
            }
        )
        if register:
            registered = deepcopy(task["required_checks"][-1])
            registered.pop("category")
            registered.pop("criteria")
            registered.update(level="slice", decision="generator-required")
            base_policy = json.loads(json.dumps(f.config["_project"]["data"]))
            f.fixture_policy = json.dumps(
                {
                    "id": "registered-generator-fixture",
                    "decisions": [
                        {
                            "id": "generator-required",
                            "type": "predicate",
                            "min_confidence": 0.4,
                            "question": "Is generation mandatory for every task?",
                        }
                    ],
                    "gates": [
                        *base_policy["gates"],
                        {"id": "generation", "at": ["implement.work"], "checks": [registered]},
                    ],
                }
            )
            f.fixture_profile.write_text(f.fixture_policy)
            f.config["_project"] = load_profile(f.fixture_profile)
            f.config["_files"].update(f.config["_project"]["files"])
            task["policy_decisions"] = {
                "generator-required": {
                    "probability": 0.9,
                    "source": "coordinator",
                    "reason": "Declared output belongs to the task's verification scope",
                }
            }
        f.g["nodes"][0].update(
            owns=["generated.txt"], resources=["project-checks"], required_check_ids=["generate"]
        )
        if initialize:
            f.init()
            f.start("write-label")

    def test_task_declared_codegen_does_not_grant_arbitrary_writer_command(self) -> None:
        with self.assertRaisesRegex(
            Invalid, "Unregistered or inapplicable Implement check: generate"
        ):
            self.generator_setup(False, register=False)
        self.assertEqual("before", (self.f.root / "generated.txt").read_text())

    def test_registered_codegen_cannot_run_after_negative_applicability_decision(self) -> None:
        self.generator_setup(False, initialize=False)
        decision = self.f.g["tasks"]["label"]["policy_decisions"]["generator-required"]
        decision.update(probability=0.1, reason="Generation is unnecessary for this scope")
        with self.assertRaisesRegex(
            Invalid, "Unregistered or inapplicable Implement check: generate"
        ):
            self.f.init()
        self.assertEqual("before", (self.f.root / "generated.txt").read_text())

    def test_registered_codegen_command_and_scope_cannot_be_substituted(self) -> None:
        self.generator_setup(False, initialize=False)
        original = deepcopy(self.f.g)
        for field, value in [
            ("argv", [sys.executable, "-c", "raise SystemExit('arbitrary command')"]),
            ("cwd", "lib"),
            ("timeout_seconds", 11),
            ("inputs", []),
        ]:
            self.f.g = deepcopy(original)
            self.f.g["tasks"]["label"]["required_checks"][-1]["execution"][field] = value
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(Invalid, "missing/changed mandatory check: generate"),
            ):
                self.f.init()
        self.f.g = original
        self.f.config["_project"]["data"]["gates"][-1]["checks"][0]["for"] = {
            "paths_any": ["unrelated/**"]
        }
        with self.assertRaisesRegex(
            Invalid, "Unregistered or inapplicable Implement check: generate"
        ):
            self.f.init()

    def test_registered_codegen_requires_current_producer_boundary(self) -> None:
        self.generator_setup(False, initialize=False)
        self.f.config["_project"]["data"]["gates"][-1]["at"] = ["implement.docs"]
        with self.assertRaisesRegex(Invalid, "registered producer boundary"):
            self.f.init()

    def test_registered_codegen_accepts_only_stronger_explicit_inputs(self) -> None:
        self.generator_setup(False, initialize=False)
        (self.f.root / "extra-generator-input.txt").write_text("extra")
        check = self.f.g["tasks"]["label"]["required_checks"][-1]
        check["execution"]["inputs"].append("extra-generator-input.txt")
        self.f.init()
        self.f.start("write-label")
        result = self.f.ledger.run_check("write-label", "generate")
        self.assertEqual("PASS", result["result"])
        self.assertIn(
            "extra-generator-input.txt",
            self.f.ledger.read()["executions"][result["execution_id"]]["input_scope"],
        )

    def test_protected_packets_cannot_promise_a_writer_command(self) -> None:
        from factory.runtime.packets.content import freeze_packet

        self.generator_setup(False)
        f = self.f
        for pilot in (True, False):
            state = f.ledger.read()
            node = next(n for n in state["graph"]["nodes"] if n["id"] == "write-label")
            writer = state["nodes"]["write-label"]
            with (
                self.subTest(pilot=pilot),
                self.assertRaisesRegex(Invalid, "CHECK_CAPABILITY_UNAVAILABLE: generate"),
            ):
                freeze_packet(
                    f.root, state, node, writer, pilot_tool=pilot, managed_linux=not pilot
                )
            self.assertNotIn("packet_file", writer)
        self.assertEqual((f.root / "generated.txt").read_text(), "before")

    def test_codegen_mutates_only_exact_outputs_and_verifies_new_snapshot(self) -> None:
        self.generator_setup(False)
        f = self.f
        packet = f.ledger.packet("write-label")
        self.assertEqual(["generate"], [c["id"] for c in packet["task"]["required_checks"]])
        self.assertEqual(
            packet["finish_requirements"]["allowed_checks"], packet["task"]["required_checks"]
        )
        self.assertEqual(["behavior"], packet["regression_check_ids"])
        result = f.ledger.run_check("write-label", "generate")
        self.assertEqual("PASS", result["result"])
        record = f.ledger.read()["executions"][result["execution_id"]]
        self.assertNotEqual(record["output_before"], record["output_after"])
        report = f.report("write-label", checks=[result], stage_result="VERIFIED")
        report["write_result"]["tests"] = ["generate"]
        with self.assertRaisesRegex(Invalid, "Regression evidence"):
            f.ledger.finish("write-label", report)
        report["write_result"]["tests"] = packet["regression_check_ids"]
        f.ledger.finish("write-label", report)
        self.assertEqual("PASS", f.verify()["outcome"])
        f.ledger.accept("accept-label")
        self.assertTrue(f.ledger.next_actions()["completion_eligible"])

    def test_codegen_rejects_change_to_another_declared_input(self) -> None:
        self.generator_setup(True)
        result = self.f.ledger.run_check("write-label", "generate")
        assert result["result"] != "RUNNING"
        if sys.platform != "darwin":
            self.assertEqual(("BLOCKED", 0), (result["result"], result["exit_code"]))
            self.assertEqual("before", (self.f.root / "generated.txt").read_text())
            return
        self.assertEqual(("FAIL", 1), (result["result"], result["exit_code"]))
        source = self.f.root / "generator-input.txt"
        self.assertEqual("input", source.read_text())
        self.assertEqual("before", (self.f.root / "generated.txt").read_text())
        self.assertRegex(
            (self.f.root / result["evidence"]).read_text(),
            r"(PermissionError|Operation not permitted).*generator-input.txt",
        )

    def test_projected_integration_writer_preserves_handoff_and_full_report_scope(self) -> None:
        f = self.f
        f.batch()
        task = f.g["tasks"]["integrated"]
        task["scope"].append("integration.txt")
        f.g["agents"]["explorer"] = {"role": "code-explorer", "profile": "code-explorer"}
        f.g["nodes"].extend(
            [
                {
                    "id": "explore-all",
                    "task": "integrated",
                    "stage": "explore",
                    "agent": "explorer",
                    "depends_on": ["accept-label", "accept-second"],
                    "owns": [],
                    "resources": [],
                },
                {
                    "id": "write-all",
                    "task": "integrated",
                    "stage": "work",
                    "agent": "author",
                    "depends_on": ["explore-all"],
                    "owns": ["integration.txt"],
                    "resources": [],
                },
            ]
        )
        verify = next(n for n in f.g["nodes"] if n["id"] == "verify-all")
        verify["depends_on"] = ["write-all"]
        f.init()
        f.complete()
        f.start("write-second")
        caveat = "Outside the integration writer scope: retries unknown; network NOT_RUN. Keep prior contract."
        f.ledger.finish("write-second", f.report("write-second", summary=caveat))
        self.assertEqual("PASS", f.verify("verify-second")["outcome"])
        f.ledger.accept("accept-second")
        f.start("explore-all", "explorer")
        self.assertEqual(task["scope"], f.ledger.packet("explore-all")["task"]["scope"])
        f.ledger.finish("explore-all", f.report("explore-all"))
        f.start("write-all")
        packet = f.ledger.packet("write-all")
        self.assertEqual(["integration.txt"], packet["task"]["scope"])
        self.assertFalse(packet["integration_tasks"])
        self.assertEqual(caveat, packet["dependency_results"]["write-second"]["report"]["summary"])
        ref = packet["dependency_results"]["write-second"]["report_ref"]
        retained = report_history.read(f.root, ref)["report"]
        assert isinstance(retained, dict)
        self.assertEqual(caveat, retained["summary"])
        draft = f.report("write-all")
        draft.pop("files")
        prepared = f.ledger.prepare_report("write-all", draft, [])
        self.assertEqual(set(task["scope"]), set(prepared["files"]))
        f.ledger.finish("write-all", prepared)
        verified = f.verify("verify-all")
        self.assertEqual("PASS", verified["outcome"])
        self.assertEqual(
            {check["id"] for check in task["required_checks"]}, set(verified["receipts"])
        )
        f.start("review-all", "judge")
        judge = f.ledger.packet("review-all")
        self.assertEqual({"label", "second"}, set(judge["integration_tasks"]))
        self.assertEqual(task["scope"], judge["task"]["scope"])
        self.assertEqual(
            set(verified["receipts"].values()),
            {
                receipt["execution_id"]
                for receipt in judge["dependency_results"]["verify-all"]["verification_receipts"]
            },
        )
        f.ledger.finish("review-all", f.report("review-all", verdict="APPROVE"))
        f.ledger.accept("accept-all")
        f.ledger.archive("completed", "scope and handoff verified")
        f.ledger.clean()
        retained = report_history.read(f.root, ref)["report"]
        assert isinstance(retained, dict)
        self.assertEqual(caveat, retained["summary"])

    def test_acceptance_rejects_stale_generator_input_after_successful_final_check(self) -> None:
        self.generator_setup(False)
        f = self.f
        result = f.ledger.run_check("write-label", "generate")
        self.assertEqual("PASS", result["result"])
        f.ledger.finish("write-label", f.report("write-label", checks=[result]))
        (f.root / "generator-input.txt").write_text("changed")
        self.assertEqual("PASS", f.verify()["outcome"])
        with self.assertRaisesRegex(Invalid, "Generated inputs or outputs changed"):
            f.ledger.accept("accept-label")
