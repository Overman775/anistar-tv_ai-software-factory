"""Behavior at the new module boundaries: drift, process receipts and policy."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from factory.adapters.acpx_adapter import prepare_prompt
from factory.database.sqlite import header_reader, layout
from factory.database.sqlite.workflow_db import DATABASE
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import material_entries
from factory.project.profile_rules import required_checks
from factory.runtime.commands.process import Process, execute_check
from factory.runtime.contracts import EscalationPolicy, Graph
from factory.runtime.scheduling import escalation
from factory.runtime.scheduling.assignment import implement_packet, validate_packet
from factory.runtime.scheduling.escalation_policy import correction_decision
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from factory.runtime.workflow_graph import validate_graph
from factory.yaml_checks import copy_bundle
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import has_current, overwrite, record_bytes


def configuration() -> dict[str, Any]:
    profile = dict(
        role="roles/implementer.md",
        contract="contracts/implementer.md",
        capabilities=dict(read=True, edit=True, commands=True, web=False),
        enforcement="instructions",
        mcp=[],
    )
    return dict(
        project="project/project.yaml",
        router="workflow/router.md",
        orchestration="workflow/orchestration.md",
        native={"max_parallel_agents": 1},
        execution={
            "max_repairs": 0,
            "retry_budgets": {"recovery": 0},
            "on_budget_exhausted": "human",
        },
        models={
            "fixture": {"id": "fixture-model", "adapter": "native"},
            "fixture-acp": {"id": "fixture-model", "adapter": "acp"},
        },
        agent_workers={
            "implementer": dict(
                profile,
                default_profile="native",
                profiles={
                    "native": dict(model="fixture"),
                    "acp": dict(model="fixture-acp"),
                },
            ),
        },
        adapters={
            "native": dict(
                harness="codex",
                runner="native",
                instructions="adapters/codex.md",
                worker_instructions="adapters/worker/codex.md",
            ),
            "acp": dict(
                harness="fixture",
                runner="acpx",
                connection="fixture",
                instructions="adapters/acpx.md",
                worker_instructions="adapters/worker/acpx.md",
            ),
        },
        acpx={
            "command": "fixture-never-execute",
            "connections": {
                "fixture": dict(
                    command="fixture-never-execute",
                    args=[],
                    max_parallel_agents=1,
                    permissions="deny-all",
                )
            },
        },
    )


def graph(profile: str) -> Graph:
    return dict(
        sources={
            "request": {
                "text": "Inspect the fixture only.",
                "acceptance": [
                    dict(
                        id="AC-01",
                        applies_to="global",
                        requirement="Fixture remains readable",
                        verification="Observe fixture contents",
                    )
                ],
            }
        },
        agents={
            "author": dict(role="implementer", profile=profile),
        },
        tasks={
            "fixture": dict(
                slice="fixture",
                source="request",
                outcome="Readable fixture",
                reason="Disposable preparation probe",
                risk="low",
                kind="fix",
                independent_review=False,
                scope=["sample.txt"],
                depends_on=[],
                acceptance_ids=["AC-01"],
                required_checks=[],
            )
        },
        nodes=[
            dict(
                id="work",
                task="fixture",
                stage="work",
                agent="author",
                depends_on=[],
                owns=["sample.txt"],
                resources=[],
            ),
            dict(
                id="verify",
                task="fixture",
                stage="verify",
                agent=None,
                depends_on=["work"],
                owns=[],
                resources=["project-checks"],
            ),
            dict(
                id="accept",
                task="fixture",
                stage="accept",
                agent=None,
                depends_on=["verify"],
                owns=[],
                resources=[],
            ),
        ],
    )


class ToolBoundaryTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_disposable_project_prepares_native_and_acp_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / ".factory"
            copy_bundle(FACTORY_ROOT, bundle)
            project = bundle / "project"
            project.mkdir()
            rule = "FIXTURE_PROJECT_RULE: preserve sample.txt."
            (project / "rules.md").write_text(rule + "\n", encoding="utf-8")
            policy = dict(
                id="fixture",
                gates=[
                    {
                        "id": "verify-sample",
                        "at": ["implement.verify"],
                        "checks": [
                            {
                                "id": "read-sample",
                                "kind": "tests",
                                "level": "slice",
                                "method": "Read the disposable sample",
                                "execution": {
                                    "argv": [sys.executable, "-c", "open('sample.txt').close()"],
                                    "cwd": ".",
                                    "timeout_seconds": 10,
                                },
                            }
                        ],
                    }
                ],
                rules={
                    audience: [dict(id="fixture-" + audience, file="rules.md")]
                    for audience in ("coordinator", "worker")
                },
            )
            (project / "project.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")
            config_file = bundle / "factory.yaml"
            config_file.write_text(yaml.safe_dump(configuration()), encoding="utf-8")
            config = load_config(config_file)
            # Only the lock-safe header read of this fixture's SQLite files may spawn.
            reader = Path(layout.__file__).with_name("recovery_files.py")
            header_reads = {
                (
                    sys.executable,
                    "-I",
                    "-B",
                    "-S",
                    str(reader),
                    str(root.resolve() / route / DATABASE),
                )
                for route in ("native", "acp")
            }
            spawn = subprocess.Popen
            read = header_reader.read

            def pipe_header(path: Path, deadline: float) -> bytes:
                command = (sys.executable, "-I", "-B", "-S", str(reader), str(path))
                if command not in header_reads:
                    raise AssertionError("Unexpected SQLite file")

                def start(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                    if tuple(argv) != (*command[:-1], "--headers") or kwargs != {
                        "stdin": subprocess.PIPE,
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.DEVNULL,
                        "bufsize": 0,
                        "env": {},
                    }:
                        raise AssertionError("Unexpected header helper")
                    return spawn(
                        argv,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        bufsize=0,
                        env={},
                    )

                with patch("subprocess.Popen", side_effect=start):
                    return read(path, deadline)

            def read_header(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                if (
                    os.name == "posix"
                    or tuple(argv) not in header_reads
                    or kwargs
                    != {
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.PIPE,
                    }
                ):
                    raise AssertionError("External process forbidden")
                return spawn(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            # The graph event loop needs its local wakeup socket before transport I/O is blocked.
            with (
                closing(asyncio.new_event_loop()) as loop,
                patch("asyncio.get_event_loop", return_value=loop),
                patch("subprocess.Popen", side_effect=read_header),
                patch.object(header_reader, "read", side_effect=pipe_header),
                patch("os.system", side_effect=AssertionError("Shell forbidden")),
                patch("socket.socket", side_effect=AssertionError("Network forbidden")),
            ):
                for route in ("native", "acp"):
                    with self.subTest(route=route):
                        workspace = root / route
                        workspace.mkdir()
                        (workspace / "AGENTS.md").write_text(
                            "Disposable workflow fixture.\n", encoding="utf-8"
                        )
                        sample = workspace / "sample.txt"
                        sample.write_text("fixture\n", encoding="utf-8")
                        entries = material_entries(
                            config["_project"],
                            workspace,
                            process="implement",
                            audience="coordinator",
                            scope=["sample.txt"],
                        )
                        self.assertIn(rule, "\n".join(entry["content"] for entry in entries))
                        ledger = Ledger(workspace)
                        config["_defaults"]["implementer"] = route
                        candidate = graph(route)
                        task = candidate["tasks"]["fixture"]
                        task["required_checks"] = required_checks(
                            config["_project"]["data"], task, final=True
                        )
                        for check in task["required_checks"]:
                            check["criteria"] = task["acceptance_ids"]
                        ledger.init(candidate, config)
                        ledger.claim(
                            "work", ticket=ledger.next_actions()["assignment_tickets"]["work"]
                        )
                        if route == "native":
                            packet = ledger.packet("work")
                            content = "\n".join(
                                entry["content"] for entry in packet["instructions"]
                            )
                        else:
                            prepared = prepare_prompt(ledger, "work")
                            content = Path(prepared["prompt"]).read_text(encoding="utf-8")
                            self.assertEqual("fixture-never-execute", prepared["create"][0])
                        self.assertIn(rule, content)
                        self.assertEqual("fixture\n", sample.read_text(encoding="utf-8"))

    @pytest.mark.level("integration")
    def test_fixture_bundle_omits_local_tooling_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ("source", "target"))
            copy_bundle(FACTORY_ROOT, source)
            artifacts = (".ruff_cache/cache", ".coverage.tmp", "htmlcov/index.html", "module.pyo")
            for name in artifacts:
                path = source / "tooling" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("local", encoding="utf-8")
            copy_bundle(source, target)
            for name in artifacts:
                self.assertFalse((target / "tooling" / name).exists())
            self.assertTrue((target / "tooling/factory/runtime/history/task_records.py").is_file())

    @pytest.mark.level("integration")
    def test_extracted_runtime_and_plan_rules_are_frozen_before_dispatch(self) -> None:
        files = [
            "tooling/bin/cli",
            "tooling/bin/cli.cmd",
            "tooling/factory/cli.py",
            "tooling/factory/planning/validate_plan.py",
            "tooling/factory/runtime/scheduling/assignment.py",
            "tooling/factory/checks/command.py",
            "tooling/factory/checks/contracts.py",
            "tooling/factory/tasks/contracts.py",
            "tooling/factory/tasks/criteria.py",
            "tooling/factory/runtime/workflow_core.py",
            "tooling/factory/runtime/workflow_config.py",
            "tooling/factory/runtime/workflow_graph.py",
            "tooling/factory/runtime/workflow_query.py",
            "tooling/factory/runtime/run_journal.py",
            "tooling/factory/runtime/transitions/checks.py",
            "tooling/factory/runtime/transitions/packets.py",
            "tooling/factory/runtime/transitions/reports.py",
            "tooling/factory/runtime/transitions/revisions.py",
            "tooling/factory/runtime/workflow_sources.py",
            "tooling/factory/runtime/commands/process.py",
            "tooling/factory/runtime/scheduling/escalation_policy.py",
            "tooling/factory/planning/plan_document.py",
            "tooling/factory/planning/plan_rules.py",
            "tooling/factory/planning/plan_revision.py",
        ]
        for relative in files:
            with self.subTest(module=relative):
                with ExitStack() as stack:
                    fixture = workflow_fixture.WorkflowFixture(stack.callback)
                    config_file = fixture.config_file(lambda c: None)
                    fixture.config = load_config(config_file)
                    fixture.init()
                    target = config_file.parent / relative
                    self.assertTrue(str(target.resolve()) in fixture.config["_files"], relative)
                    target.write_text(target.read_text() + "\n# changed policy\n")
                    with self.assertRaisesRegex(Invalid, "drift"):
                        fixture.claim("write-label")

    @pytest.mark.level("integration")
    def test_process_runner_publishes_pid_before_wait_and_preserves_failure(self) -> None:
        events: list[tuple[str, object]] = []

        class Process:
            pid = 42
            code = 7

            def wait(self, timeout: float | None = None) -> int:
                events.append(("wait", timeout))
                return self.code

            def kill(self) -> None:
                raise AssertionError("Unexpected kill on completed process")

        def popen(argv: list[str], **kwargs: Any) -> Process:
            events.append(("spawn", argv))
            kwargs["stdout"].write(b"failure evidence")
            return Process()

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.log"
            result = execute_check(
                {"argv": ["fake-check"], "cwd": ".", "timeout_seconds": 9},
                Path(directory),
                output,
                lambda pid: events.append(("started", pid)),
                popen=popen,
            )
            self.assertEqual((7, "FAIL", None), result)
            self.assertEqual([("spawn", ["fake-check"]), ("started", 42), ("wait", 9)], events)
            self.assertEqual(b"failure evidence", output.read_bytes())
            Process.code = -9
            code, status, error = execute_check(
                {"argv": ["fake-check"], "cwd": ".", "timeout_seconds": 9},
                Path(directory),
                Path(directory) / "killed.log",
                lambda _: None,
                popen=popen,
            )
            self.assertEqual((code, status), (-9, "BLOCKED"))
            self.assertIn("normal exit", error or "")

    @pytest.mark.level("integration")
    def test_corrupt_persisted_types_fail_before_a_transition_or_write(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        fixture.init()
        state = json.loads(record_bytes(fixture.ledger))
        state["counters"] = {"label:tests": "zero"}
        overwrite(fixture.ledger, state)
        before = record_bytes(fixture.ledger)
        with self.assertRaisesRegex(Invalid, "Invalid persisted state.*counters"):
            fixture.claim("write-label")
        self.assertEqual(before, record_bytes(fixture.ledger))

    @pytest.mark.level("integration")
    def test_disabled_escalation_survives_state_roundtrip(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        config_file = fixture.config_file(
            lambda c: c["agent_workers"]["implementer"]["profiles"]["implementer"].update(
                escalation=None
            )
        )
        fixture.config = load_config(config_file)
        fixture.init()
        self.assertIsNone(fixture.ledger.read()["config"]["profiles"]["implementer"]["escalation"])
        fixture.claim("write-label")

    @pytest.mark.level("integration")
    def test_invalid_state_is_rejected_before_initial_write_or_save(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        # Reject malformed source metadata before the first ledger write.
        fixture.g["sources"]["request"]["plan_revision"] = "one"
        with self.assertRaisesRegex(Invalid, "Invalid workflow graph.*plan_revision"):
            fixture.init()
        self.assertFalse(has_current(fixture.ledger))
        fixture.g["sources"]["request"].pop("plan_revision")
        state = fixture.init()
        before = record_bytes(fixture.ledger)
        invalid = json.loads(json.dumps(state))
        invalid["counters"] = {"label:tests": "zero"}
        with self.assertRaisesRegex(Invalid, "Invalid persisted state.*counters"):
            fixture.ledger.save(invalid, "invalid")
        self.assertEqual(before, record_bytes(fixture.ledger))

    @pytest.mark.level("integration")
    def test_ledger_rejects_unknown_nested_fields_and_bool_counter(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        state = fixture.init()
        for path, value, location in (
            ("unexpected", "secret input must stay out of errors", "extra field"),
            ("attempt", True, "attempt"),
        ):
            with self.subTest(path=path):
                raw = json.loads(json.dumps(state))
                raw["nodes"]["write-label"][path] = value
                if path == "attempt":
                    # SQLite stores booleans as integers. Reject this at the typed repository boundary.
                    with self.assertRaisesRegex(Invalid, rf"nodes\.\*.*{location}"):
                        fixture.ledger.runs.save_progress(fixture.root, raw, ())
                    continue
                overwrite(fixture.ledger, raw)
                with self.assertRaisesRegex(Invalid, rf"nodes\.\*.*{location}") as caught:
                    fixture.ledger.read()
                self.assertNotIn("secret input", str(caught.exception))

    @pytest.mark.level("integration")
    def test_graph_intake_rejects_missing_and_null_full_records(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        for field in (
            "kind",
            "risk",
            "independent_review",
            "source",
            "scope",
            "required_checks",
            "acceptance_ids",
        ):
            for missing in (True, False):
                graph = deepcopy(f.g)
                if missing:
                    del graph["tasks"]["label"][field]
                else:
                    graph["tasks"]["label"][field] = None
                with self.subTest(field=field, missing=missing):
                    with self.assertRaisesRegex(Invalid, rf"tasks\.\*\.{field}"):
                        validate_graph(graph, f.config, f.root)
                    with self.assertRaisesRegex(Invalid, rf"tasks\.\*\.{field}"):
                        f.ledger.init(graph, f.config)
                    self.assertFalse(has_current(f.ledger))

        for field in ("id", "task", "stage", "agent", "depends_on"):
            graph = deepcopy(f.g)
            del graph["nodes"][0][field]
            with self.subTest(node_field=field):
                with self.assertRaisesRegex(Invalid, rf"nodes\.0\.{field}"):
                    f.ledger.init(graph, f.config)
                self.assertFalse(has_current(f.ledger))

    @pytest.mark.level("integration")
    def test_persisted_assignment_enforces_full_nested_contract(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.init()
        f.start("write-label")
        current = f.ledger.read()
        original = record_bytes(f.ledger)
        for key, payload, reason in (
            (
                "task",
                {**current["nodes"]["write-label"]["assignment"]["task"], "scope": 123},
                "assignment.task.scope",
            ),
            (
                "source",
                {
                    key: value
                    for key, value in current["nodes"]["write-label"]["assignment"][
                        "source"
                    ].items()
                    if key != "snapshot"
                },
                "assignment.source.snapshot",
            ),
            ("requirements", {}, "assignment.requirements"),
            ("unknown", 42, "assignment.*extra field"),
        ):
            with self.subTest(key=key):
                invalid = json.loads(json.dumps(current))
                invalid["nodes"]["write-label"]["assignment"][key] = payload
                with self.assertRaisesRegex(Invalid, reason):
                    f.ledger.save(invalid, "invalid")
                self.assertEqual(original, record_bytes(f.ledger))
                overwrite(f.ledger, invalid)
                with self.assertRaisesRegex(Invalid, reason):
                    f.ledger.read()
                overwrite(f.ledger, json.loads(original))

    @pytest.mark.level("integration")
    def test_ledger_requires_source_locks_added_during_intake(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        self.assertNotIn("hash", f.g["sources"]["request"])
        validate_graph(f.g, f.config, f.root)
        f.init()
        original = record_bytes(f.ledger)
        for field in ("hash", "content_hash", "snapshot", "kind", "execution_mode"):
            with self.subTest(field=field):
                invalid = json.loads(original)
                del invalid["graph"]["sources"]["request"][field]
                with self.assertRaisesRegex(Invalid, rf"graph\.sources\.\*\.{field}"):
                    f.ledger.save(invalid, "invalid")
                self.assertEqual(original, record_bytes(f.ledger))
                overwrite(f.ledger, invalid)
                with self.assertRaisesRegex(Invalid, rf"graph\.sources\.\*\.{field}"):
                    f.ledger.read()
                overwrite(f.ledger, json.loads(original))

    @pytest.mark.level("integration")
    def test_packet_rejects_invalid_owned_projections_before_publishing(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.init()
        f.claim("write-label")
        state = f.ledger.read()
        correction = escalation.worker_context(state, "label")
        for producer, payload, reason in (
            (
                "escalation.worker_context",
                {**correction, "remaining_retries": {"repair": "unbounded", "recovery": 0}},
                r"correction.remaining_retries.*repair",
            ),
            (
                "escalation.worker_context",
                {
                    **correction,
                    "session_handoffs": [{"agent": "author", "handoff": "ready", "extra": True}],
                },
                "correction.session_handoffs.0.*extra field",
            ),
            (
                "review_findings.view",
                {"REV-1": {"status": 123, "blocking": "yes"}},
                r"review_findings\.\*\.blocking",
            ),
        ):
            with self.subTest(producer=producer, reason=reason):
                with patch(
                    "factory.runtime.scheduling.assignment." + producer, return_value=payload
                ):
                    with self.assertRaisesRegex(Invalid, reason):
                        f.ledger.prepare_packet("write-label")
                self.assertEqual(state, f.ledger.read())
                self.assertEqual([], list(f.ledger.dir.glob("*.packet.json")))
        self.assertIn("sha256", f.ledger.prepare_packet("write-label"))

    @pytest.mark.level("integration")
    def test_check_specs_reject_missing_and_null_fields_at_ledger_boundaries(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.require_fixture_review()
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        self.assertEqual("PASS", f.verify()["outcome"])
        f.start("review-label")
        state = f.ledger.read()
        original = record_bytes(f.ledger)
        [rid] = state["executions"]
        for location in ("graph", "assignment task", "execution"):
            for field in ("id", "kind", "category", "criteria", "method", "execution"):
                for missing in (True, False):
                    raw = json.loads(original)
                    assignment = raw["nodes"]["review-label"]["assignment"]
                    if location == "graph":
                        spec = raw["graph"]["tasks"]["label"]["required_checks"][0]
                    elif location == "assignment task":
                        spec = assignment["task"]["required_checks"][0]
                    else:
                        spec = raw["executions"][rid]["spec"]
                    if missing:
                        del spec[field]
                    else:
                        spec[field] = None
                    reason = (
                        "discriminator" if field == "kind" and location != "execution" else field
                    )
                    with self.subTest(location=location, field=field, missing=missing):
                        with self.assertRaisesRegex(Invalid, reason):
                            f.ledger.save(raw, "invalid check spec")
                        self.assertEqual(original, record_bytes(f.ledger))
                        overwrite(f.ledger, raw)
                        with self.assertRaisesRegex(Invalid, reason):
                            f.ledger.read()
                        with self.assertRaisesRegex(Invalid, reason):
                            f.ledger.prepare_packet("review-label")
                        overwrite(f.ledger, json.loads(original))
        self.assertEqual([], list(f.ledger.dir.glob("*.packet.json")))
        self.assertIn("sha256", f.ledger.prepare_packet("review-label"))

    @pytest.mark.level("integration")
    def test_worker_packet_rejects_incomplete_check_specs_before_publication(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.init()
        f.start("write-label")
        state = f.ledger.read()
        original = record_bytes(f.ledger)
        packet = implement_packet(state, "write-label")
        self.assertEqual(packet, validate_packet(packet))
        check = state["graph"]["tasks"]["label"]["required_checks"][0]
        for invalid in ({}, None, {**check, "execution": None}):
            malformed = deepcopy(packet)
            malformed["task"]["required_checks"] = [invalid]
            with self.subTest(spec=invalid), self.assertRaisesRegex(ValueError, "required_checks"):
                validate_packet(malformed)
        projected = deepcopy(packet["task"])
        projected["required_checks"] = [deepcopy(check)]
        projected["required_checks"][0].pop("id")
        with (
            patch("factory.runtime.scheduling.assignment.projected_task", return_value=projected),
            self.assertRaisesRegex(Invalid, r"required_checks\.0\..*\.id"),
        ):
            f.ledger.prepare_packet("write-label")
        self.assertEqual(original, record_bytes(f.ledger))
        self.assertEqual([], list(f.ledger.dir.glob("*.packet.json")))

    @pytest.mark.level("integration")
    def test_graph_distinguishes_observation_and_command_specs(self) -> None:
        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        command = f.g["tasks"]["label"]["required_checks"][0]
        invalid_command = deepcopy(command)
        invalid_command["execution"]["argv"] = []
        f.g["tasks"]["label"]["required_checks"][0] = invalid_command
        with self.assertRaisesRegex(Invalid, r"required_checks\.0\.tests\.execution.*argv"):
            f.init()
        self.assertFalse(has_current(f.ledger))
        observation = {**command, "kind": "observation"}
        f.g["tasks"]["label"]["required_checks"][0] = observation
        with self.assertRaisesRegex(Invalid, r"required_checks\.0\.observation\..*extra field"):
            f.init()
        self.assertFalse(has_current(f.ledger))
        del observation["execution"]
        observation.update(id="visible-sample", assessor="judge", category="acceptance")
        f.g["tasks"]["label"]["required_checks"] = [command, observation]
        f.require_fixture_review()
        f.init()
        f.start("write-label")
        state = f.ledger.read()
        packet = implement_packet(state, "write-label")
        self.assertTrue(packet["finish_requirements"]["require_writes_ready"])
        self.assertEqual([], packet["task"]["required_checks"])
        self.assertNotIn("check_commands", packet)
        task = state["graph"]["tasks"]["label"]
        self.assertEqual([command, observation], task["required_checks"])
        self.assertEqual(task["acceptance_ids"], packet["task"]["acceptance_ids"])
        self.assertEqual(task["scope"], packet["task"]["scope"])
        assignment = state["nodes"]["write-label"]["assignment"]
        self.assertNotIn("regression_check_ids", assignment["requirements"])
        tests = packet["regression_check_ids"]
        self.assertEqual(["behavior"], tests)
        report = f.report("write-label")
        for unassigned in ("unknown", observation["id"]):
            report["write_result"]["tests"] = [unassigned]
            with (
                self.subTest(check=unassigned),
                self.assertRaisesRegex(Invalid, "Regression evidence"),
            ):
                f.ledger.finish("write-label", report)
            self.assertEqual(state, f.ledger.read())
        report["write_result"]["tests"] = tests
        f.ledger.finish("write-label", report)
        self.assertEqual("PASS", f.verify()["outcome"])

    @pytest.mark.level("integration")
    def test_report_validation_redacts_discriminator_and_dynamic_key(self) -> None:
        import traceback

        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.init()
        f.start("write-label")
        report = f.report("write-label")
        sentinel = "SENTINEL_TOKEN_DO_NOT_PRINT"
        for updates, field in (
            (
                {"review_checks": [{"id": "C", "result": sentinel}]},
                r"review_checks\.0: Unrecognized discriminator value",
            ),
            ({"files": {sentinel: False}}, r"files\.\*: Input should be a valid string"),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(Invalid, field) as caught:
                    f.ledger.finish("write-label", {**report, **updates})
                self.assertNotIn(sentinel, "".join(traceback.format_exception(caught.exception)))
        self.assertEqual("running", f.ledger.read()["nodes"]["write-label"]["status"])

    @pytest.mark.level("integration")
    def test_terminal_report_rejects_number_and_false(self) -> None:
        from factory.runtime.state_io import parse_report

        f = workflow_fixture.WorkflowFixture(self.addCleanup)
        f.init()
        f.start("write-label")
        report = f.report("write-label")
        self.assertIs(parse_report(report)["terminal"], True)
        for raw in (False, 1, "true"):
            with self.subTest(raw=raw), self.assertRaisesRegex(Invalid, "terminal"):
                parse_report({**report, "terminal": raw})

    @pytest.mark.level("unit")
    def test_execution_rejects_explicit_null_and_numeric_coercion(self) -> None:
        from factory.checks.command import validate_execution

        command = {"argv": ["tool"], "cwd": ".", "timeout_seconds": 10}
        self.assertEqual(command, validate_execution(command))
        for field, value in (
            ("timeout_seconds", True),
            ("timeout_seconds", "10"),
            ("inputs", None),
            ("stages", []),
        ):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                validate_execution({**command, field: value})

    @pytest.mark.level("unit")
    def test_exhausted_budget_wins_over_escalation(self) -> None:
        policy: EscalationPolicy = {"to": "senior", "after_failed_attempts": 2}
        self.assertEqual(
            ("human", "human"), correction_decision("quality", "middle", policy, 2, 1, 1)
        )
        self.assertEqual(
            ("senior", "escalate"), correction_decision("quality", "middle", policy, 2, 0, 1)
        )
        self.assertEqual(
            ("middle", "retry"), correction_decision("quality", "middle", policy, 1, 0, 1)
        )
        self.assertEqual(
            ("middle", "blocked"), correction_decision("environment", "middle", policy, 3, 0, 1)
        )


if __name__ == "__main__":
    unittest.main()
