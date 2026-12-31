from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import IO, Any, Literal, cast
from unittest.mock import Mock, patch

import pytest

from factory.adapters.acpx_adapter import (
    build_command,
    install_connection,
    prepare_prompt,
    run_operation,
)
from factory.contracts.runs import FactSource, RunAddress
from factory.database.provider import current_database
from factory.database.sqlite import (
    isolated_run_history,
    review_db,
    sqlite_history_repository,
    sqlite_run_repository,
    workflow_db,
)
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.sqlite_teacher_job_repository import insert_event
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import (
    Answer,
    Base,
    CollectionGrant,
    CollectRequest,
    Request,
    Run,
)
from factory.isolated_runs.history import accept_result, ready_result
from factory.isolated_runs.project import git
from factory.isolated_runs.receiver_commands import ask, record_isolated_answer
from factory.isolated_runs.receiver_read import observe, result_from_state, validate_pilot_journal
from factory.locations import DirectoryIdentity, Installation
from factory.paths import FACTORY_ROOT
from factory.processes.records import ProcessRun, ProcessState
from factory.review.report_versions import versioned_report
from factory.runtime import teacher
from factory.runtime.contracts import ExecutionPolicy, FindingRecord, Report
from factory.runtime.history import report_history
from factory.runtime.history.document import render
from factory.runtime.history.task_records import read_task, resolve_evidence
from factory.runtime.observability import export_policy
from factory.runtime.run_repository import ArchiveReference
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.scheduling.assignment import implement_packet
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import instruction_pin, load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest, read_json, snapshot
from factory.runtime.workflow_graph import diagram, validate_graph
from factory.runtime.workflow_sources import lock_source
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime.store_fixture import has_current, overwrite, record_bytes
from tests.factory.runtime.test_project_store import local_closure_fixture
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.fixture_bundle import ROOT as ROOT

_TOOLS = Path(__file__).resolve().parents[3] / "bin"


@pytest.mark.level("integration")
class WorkflowTests(unittest.TestCase, WorkflowFixture):
    def setUp(self) -> None:
        WorkflowFixture.__init__(self, self.addCleanup)

    def test_isolated_worker_failure_remains_active_until_owner_authorizes_final_failure(
        self,
    ) -> None:
        state = self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label", "FAIL"))
        failed_check = self.ledger.read()
        self.assertEqual(failed_check["status"], "active")
        self.assertEqual(failed_check["nodes"]["write-label"]["status"], "blocked")
        self.assertIsNone(result_from_state(failed_check))
        directory = self.root / ".factory/memory/test-isolated-receiver"
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(self.ledger.root),
            config_path=".factory/factory.yaml",
            task="Controlled failure",
            mode="worktree",
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        self.assertEqual(observe(directory).unresolved_nodes, ["write-label"])
        with patch.dict(os.environ, {CONTROL: str(directory)}):
            with self.assertRaisesRegex(Invalid, "recorded owner answer"):
                self.ledger.archive("failed", "Unrecoverable fixture failure")
            question = ask(self.root, "Close with the observed failure?", final_failure=True)
            held = self.ledger.read()
            self.assertEqual(question, ask(self.root, question.text, final_failure=True))
            for action in (None, "Replace the question"):
                with self.assertRaisesRegex(Invalid, "owner question"):
                    self.ledger.set_paused(action)
                self.assertEqual(held, self.ledger.read())
            reply = Answer(
                question=question.id, text="Yes, record the failure.", authorize_failure=True
            )
            self.assertTrue(record_isolated_answer(directory, binding, reply))
            self.ledger.archive("failed", "Unrecoverable fixture failure", authority=question.id)
        archive = self.ledger.history.archived_state(self.root, state["run_id"])
        result = result_from_state(archive)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(archive["isolated_failure_authority"], question.id)

    def test_manual_pause_and_owner_answer_cannot_release_each_other(self) -> None:
        state = self.init()
        directory = self.root / ".factory/memory/question-test"
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(self.ledger.root),
            config_path=".factory/factory.yaml",
            task="manual pause",
            mode="worktree",
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        with patch.dict(os.environ, {CONTROL: str(directory)}):
            self.ledger.set_paused("Waiting for a project decision")
            held = self.ledger.read()
            with self.assertRaisesRegex(Invalid, "manual pause"):
                ask(self.root, "Proceed?")
            self.assertEqual(held, self.ledger.read())
            self.ledger.set_paused(None)
            question = ask(self.root, "Proceed?")
            self.assertEqual(question, ask(self.root, "Proceed?"))
            answer = Answer(question=question.id, text="Proceed")
            self.assertTrue(record_isolated_answer(directory, binding, answer))
            self.ledger.set_paused("Follow up")
            held = self.ledger.read()
            self.assertFalse(record_isolated_answer(directory, binding, answer))
            self.assertEqual(held, self.ledger.read())
            self.ledger.set_paused(None)
            self.assertNotIn("pause_reason", self.ledger.read())
            self.assertEqual("Proceed", self.ledger.read()["isolated_answers"][question.id])

    def test_installed_runtime_seals_without_receiver_settings(self) -> None:
        import yaml

        config_file = self.config_file(
            lambda settings: settings.update(
                telemetry={
                    "enabled": True,
                    "endpoint": "https://trace-marker.invalid/v1/traces",
                    "headers": {"Authorization": "Bearer ${env:FACTORY_A_TRACE_MARKER}"},
                },
                logs={"enabled": True, "endpoint": "https://log-marker.invalid/v1/logs"},
            )
        )
        info = config_file.parent.stat()
        installation = Installation(
            DirectoryIdentity(path=str(config_file.parent), device=info.st_dev, inode=info.st_ino),
            config_file.parent / "tooling",
            config_file.parent,
            False,
        )
        settings = yaml.safe_load(config_file.read_text())
        del settings["project"]
        settings["source"] = {"kind": "local", "path": str(config_file.parent)}
        pins = set()
        modes: tuple[Literal["shared", "worktree"], ...] = ("shared", "worktree")
        for index, mode in enumerate(modes):
            runtime = WorkflowFixture(self.addCleanup)
            manifest = runtime.root / ".factory/project.yaml"
            manifest.parent.mkdir()
            manifest.write_text("factory: current\n" + runtime.profile_text())
            settings["execution"]["workspace"] = mode
            config_file.write_text(yaml.safe_dump(settings))
            config = load_config(
                config_file, installation=installation, workspace_root=runtime.root
            )
            pins.add(instruction_pin(config))
            self.assertNotIn("telemetry", config)
            self.assertNotIn("logs", config)
            with (
                patch(
                    "factory.runtime.observability.export_policy.installed_method",
                    return_value=config_file.parent,
                ),
                patch(
                    "factory.runtime.observability.export_policy.development_install",
                    return_value=False,
                ),
                patch("factory.runtime.observability.export_policy.settings", return_value={}),
            ):
                self.assertTrue(export_policy.enabled(runtime.root))
                self.assertIsNotNone(export_policy.logs_settings(runtime.root))
            control = runtime.root / "fixture-control"
            binding = Binding(
                run_id=f"run-{index + 1:012x}",
                workspace=str(runtime.root),
                config_path=str(config_file),
                mode=mode,
                task="Pin installed runtime settings",
            )
            atomic_json(control / "start.json", binding.model_dump(mode="json"))
            with patch.dict(os.environ, {CONTROL: str(control)}):
                state = runtime.ledger.init(runtime.g, config)
                self.assertEqual(
                    ("managed", mode), (state["origin"], state["config"]["execution"]["workspace"])
                )
                lifecycle_graph.archive(
                    runtime.ledger, "cancelled", "configuration snapshot inspected", None
                )
                verified = sqlite_history_repository.inventory(runtime.root, binding.run_id)
            raw = workflow_db.database_path(runtime.root).read_bytes()
            for marker in (
                b"trace-marker.invalid",
                b"log-marker.invalid",
                b"FACTORY_A_TRACE_MARKER",
            ):
                self.assertNotIn(marker, raw)
            self.assertEqual(instruction_pin(config), instruction_pin(verified.state["config"]))
        self.assertEqual(2, len(pins))
        config_file.unlink()
        with patch.dict(os.environ, {CONTROL: str(control)}):
            final = sqlite_history_repository.inventory(runtime.root, binding.run_id)
        self.assertEqual("worktree", final.state["config"]["execution"]["workspace"])

    def test_isolated_archive_import_preserves_teacher_event_identity(self) -> None:
        run_id = "run-222222222222"
        git(self.root, "init", "-q", "-b", "develop")
        (self.root / ".git/info/exclude").write_text("/.factory/\n")
        git(self.root, "add", "AGENTS.md", "lib", "fixture-project.yaml")
        git(self.root, "commit", "-qm", "Fixture base")
        base = git(self.root, "rev-parse", "HEAD")
        directory = self.root / ".factory/memory/test-isolated-receiver"
        profile = self.config["_project"]["data"]["id"]
        grant = CollectionGrant(allowed=False, policy_sha256="0" * 64)
        binding = Binding(
            run_id=run_id,
            workspace=str(self.ledger.root),
            config_path=self.config["_path"],
            task="Publish the accepted Teacher evidence",
            mode="container",
            source_branch="develop",
            profile_id=profile,
            collection=grant,
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        with (
            patch.dict(os.environ, {CONTROL: str(directory)}),
            patch("factory.runtime.workflow.managed_worker_admission", return_value=False),
        ):
            self.assertEqual(self.init()["run_id"], run_id)
            self.complete()
            with review_db.database(self.root, create=True):
                pass
            git(self.root, "commit", "--allow-empty", "-qm", "Fixture accepted")
            accepted = git(self.root, "rev-parse", "HEAD")
            lifecycle_graph.archive(
                self.ledger, "completed", "Accepted", None, accepted_sha=accepted
            )
            state = self.ledger.read()
            original_key = state["final_teacher_event"]
            with workflow_db.database(self.root) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM teacher_jobs").fetchone(), (0,))
                seed = sqlite_history_repository._inventory(db, run_id).teacher_seed
                assert seed is not None
                insert_event(db, seed, eligible=False)
                db.execute(
                    "UPDATE teacher_jobs SET done=1,resolution=? WHERE id=?",
                    ("Mutable job was completed after the worker seal", original_key),
                )
            report = next(
                ref for ref in state["report_index"].values() if ref["node_id"] == "write-label"
            )
            original_report = report_history.read(self.root, report)["report"]
            with self.assertRaisesRegex(Invalid, "Control owns cleanup for a managed run"):
                self.ledger.clean()
        result = result_from_state(state)
        assert result is not None
        request = CollectRequest(
            source=FactSource(
                address=RunAddress(factory_id="fixture", run_id=run_id),
                resource_id=binding.workspace,
            ),
            profile_id=profile,
            collection=grant,
            request_id="a" * 32,
            purpose="closure",
            result=result,
        )
        with workflow_db.read_only(), workflow_db.database(self.root) as db:
            db.execute("BEGIN")
            closed = isolated_run_history.capture_closed_journal(db, self.root, request)
        isolated_run_history.verify_closed_journal(closed)
        self.assertEqual({}, closed.review_cuts)
        self.assertEqual((), closed.review_documents)
        host = self.root / "controller"
        host.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "develop", str(host)], check=True)
        git(host, "fetch", "--no-tags", str(self.root), base)
        git(host, "reset", "--hard", "FETCH_HEAD")
        definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
        owner = Run(
            id=run_id,
            request=Request(key=run_id, task=binding.task),
            config_path=".factory/factory.yaml",
            definition=definition,
            definition_sha256=digest(definition.encode()),
            mode="worktree",
            created_at=0,
            stage="archive",
            prepared_at=1.0,
            resource_id=str(self.root),
            reserved=True,
            source_branch="develop",
            base=Base(commit=base, branch="develop"),
            profile_id=profile,
            collection=grant,
            journal=workflow_db.DATABASE,
            result=result,
        )
        registry = Registry(host.resolve())
        registry.submit(owner.request, owner.config_path, lambda: owner)
        prepared = local_closure_fixture(
            host.resolve(), self.root, workflow_db.database_path(self.root), owner
        )
        with patch("factory.isolated_runs.history.load_config", return_value=self.config):
            receipt = accept_result(host.resolve(), owner, prepared, None, self.root)
            self.assertEqual(ready_result(host.resolve(), run_id), receipt)
            shutil.move(self.root / ".factory/memory", self.root / "released-runtime-memory")
            self.assertFalse(has_current(self.ledger))
            self.assertEqual(accept_result(host.resolve(), owner, None, None, None), receipt)
            self.assertEqual(ready_result(host.resolve(), run_id), receipt)
        state = Ledger(host).history.archived_state(host.resolve(), run_id)
        key = state["final_teacher_event"]
        self.assertEqual(key, original_key)
        self.assertEqual([key], teacher.pending(host))
        event = teacher.read_event(host, key)
        self.assertEqual((run_id, "refs/heads/develop"), (event.incident, event.checkout))
        self.assertFalse(event.done)
        report = next(
            ref for ref in state["report_index"].values() if ref["node_id"] == "write-label"
        )
        self.assertEqual(report_history.read(host, report)["report"], original_report)

    def test_cli_diagram_renders_graph_and_status_identifies_current_dispatch(self) -> None:
        self.init()
        self.claim("write-label")
        argv = [*CLI, "workflow", "--workspace", str(self.root), "diagram"]
        default = subprocess.run(argv, capture_output=True, text=True, check=True)
        machine = subprocess.run([*argv, "--json"], capture_output=True, text=True, check=True)
        native = subprocess.run(
            [*argv, "--view", "pydantic", "--json"], capture_output=True, text=True, check=True
        )
        mermaid = json.loads(native.stdout)["result"]["mermaid"]
        self.assertIn("stateDiagram-v2", mermaid)
        self.assertIn("node_0: write-label", mermaid)
        self.assertIn("node_1: verify-label", mermaid)
        self.assertIn("node_0 --> node_1", mermaid)
        state = self.ledger.read()
        self.assertTrue(default.stdout.startswith("sequenceDiagram\n"))
        self.assertEqual(
            json.loads(machine.stdout),
            {
                "ok": True,
                "result": {
                    "run_id": state["run_id"],
                    "mermaid": default.stdout.rstrip("\n") + "\n",
                },
            },
        )
        status = subprocess.check_output([*argv[:-1], "status"], text=True)
        dispatch = json.loads(status)["result"]["dispatches"]["write-label"]
        self.assertEqual("reserved", dispatch["status"])
        self.assertEqual(state["nodes"]["write-label"]["dispatch_id"], dispatch["dispatch_id"])

    def test_orchestrator_alias_is_optional_and_must_be_known(
        self,
    ) -> None:
        import yaml

        path = self.config_file(lambda c: c.pop("orchestrator", None))
        self.assertNotIn("orchestrator", load_config(path))
        raw = yaml.safe_load(path.read_text())
        raw["orchestrator"] = {"model": "missing"}
        path.write_text(yaml.safe_dump(raw))
        with self.assertRaisesRegex(Invalid, "orchestrator model"):
            load_config(path)

    def test_cli_config_reports_default_role_routes_and_preserves_pin_output(self) -> None:
        path = self.config_file(
            lambda c: c["agent_workers"]["implementer"].update(
                default_profile="middle-implementer-zcode"
            )
        )
        command = [
            *CLI,
            "workflow",
            "--workspace",
            str(self.root),
            "--config",
            str(path),
            "config",
        ]

        def call(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*command, *args], capture_output=True, text=True, timeout=30, check=False
            )

        plain, complete = call(), call("--json")
        self.assertEqual(0, plain.returncode, plain.stderr)
        self.assertEqual(0, complete.returncode, complete.stderr)
        view = json.loads(complete.stdout)["result"]
        self.assertEqual({"pin", "profiles", "limits"}, view.keys())
        self.assertRegex(plain.stdout, r"^[a-f0-9]{64}\n$")
        self.assertEqual(plain.stdout.strip(), view["pin"])
        for role, expected in (
            (
                "teacher",
                {
                    "profile": "teacher",
                    "model": "sol-medium",
                    "model_id": "gpt-6.2-sol",
                    "effort": "medium",
                    "adapter": "codex",
                    "harness": "codex",
                    "runner": "native",
                },
            ),
            (
                "implementer",
                {
                    "profile": "middle-implementer-zcode",
                    "model": "glm-5-3",
                    "model_id": r"builtin:zai-coding-plan\GLM-5.3",
                    "effort": None,
                    "adapter": "zcode",
                    "harness": "zcode",
                    "runner": "acpx",
                    "connection": "zcode",
                },
            ),
        ):
            with self.subTest(role=role):
                text, structured = call("--role", role), call("--role", role, "--json")
                self.assertEqual(0, text.returncode, text.stderr)
                self.assertEqual(0, structured.returncode, structured.stderr)
                self.assertIn(str(expected["model_id"]), text.stdout)
                self.assertIn(f"runner {expected['runner']}", text.stdout)
                self.assertEqual(
                    {"role": role, **expected}, json.loads(structured.stdout)["result"]
                )
        invalid = call("--role", "unconfigured", "--json")
        self.assertEqual(1, invalid.returncode)
        self.assertIn("Unknown worker role", json.loads(invalid.stdout)["error"]["message"])

    def test_python_init_checks_supplied_config_pin_before_creating_run(self) -> None:
        from factory.runtime.workflow_config import instruction_pin

        pin = instruction_pin(self.config)
        for invalid in ("", "config.json", instruction_pin({**self.config, "_files": {}})):
            with (
                self.subTest(invalid=type(invalid)),
                self.assertRaisesRegex(Invalid, "changed since snapshot"),
            ):
                self.ledger.init(self.g, self.config, config_pin=invalid)
            self.assertFalse(self.ledger.runs.has_current(self.root))
        self.assertEqual(self.ledger.init(self.g, self.config, config_pin=pin)["status"], "active")

    def test_pinned_entry_rejects_changed_instructions_before_init(self) -> None:
        path = self.config_file(lambda c: None)
        from factory.runtime.graph_inputs import propose

        graph = propose(self.root, self.g)
        command = [
            *CLI,
            "workflow",
            "--workspace",
            str(self.root),
            "--config",
            str(path),
        ]
        result = subprocess.run(command + ["config"], capture_output=True, text=True, check=True)
        pin = result.stdout.strip()
        init = command + ["init", str(graph), "--config-pin", pin]
        for index, relative in enumerate(
            (
                "skills/factory-implement/SKILL.md",
                "roles/orchestrator.md",
                "contracts/orchestrator.md",
                "workflow/README.md",
                "contracts/common/agent-checkpoint.md",
                "skills/factory-implement/references/execution-source-contract.md",
            )
        ):
            file = path.parent / relative
            original = file.read_text()
            file.write_text(original + "\nchanged\n")
            read_args = command + ["read-instructions", pin, relative]
            read = (
                subprocess.run(read_args, capture_output=True, text=True)
                if index == 0
                else invoke_cli(read_args[len(CLI) :], cwd=Path.cwd())
            )
            self.assertNotEqual(0, read.returncode)
            self.assertNotIn("changed\n", read.stdout)
            rejected = (
                subprocess.run(init, capture_output=True, text=True)
                if index == 0
                else invoke_cli(init[len(CLI) :], cwd=Path.cwd())
            )
            self.assertNotEqual(0, rejected.returncode, relative)
            self.assertIn("changed since snapshot", rejected.stderr)
            self.assertFalse(has_current(self.ledger))
            file.write_text(original)
        result = subprocess.run(
            command + ["read-instructions", pin, "roles/orchestrator.md"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            (path.parent / "roles/orchestrator.md").read_text(),
            json.loads(result.stdout)["result"][0]["content"],
        )
        result = subprocess.run(init, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_init_rechecks_loaded_instruction_bytes(self) -> None:
        path = self.config_file(lambda c: None)
        self.config = load_config(path)
        file = path.parent / "roles/orchestrator.md"
        file.write_text(file.read_text() + "\nchanged\n")
        with self.assertRaisesRegex(Invalid, "drift"):
            self.init()
        self.assertFalse(has_current(self.ledger))
        self.assertNotIn("hash", self.g["sources"]["request"])

    def test_missing_execution_source_contract_rejects_config(self) -> None:
        path = self.config_file(lambda c: None)
        (path.parent / "skills/factory-implement/references/execution-source-contract.md").unlink()
        with self.assertRaisesRegex(Invalid, "Missing factory dependency"):
            load_config(path)

    def test_configuration_hashes_each_package_module_once_and_requires_known_modules(self) -> None:
        config = self.config_file(lambda c: None)
        module = config.parent / "tooling/factory/runtime/workflow.py"
        reads: list[Path] = []
        original = Path.read_bytes

        def observed(path: Path) -> bytes:
            reads.append(path)
            return original(path)

        with patch.object(Path, "read_bytes", observed):
            load_config(config)
        self.assertEqual(1, sum(path.resolve() == module.resolve() for path in reads))
        module.unlink()
        with self.assertRaisesRegex(Invalid, "Missing factory dependency"):
            load_config(config)

    def test_new_tooling_module_changes_the_executable_set_before_dispatch(self) -> None:
        path = self.config_file(lambda c: None)
        self.config = load_config(path)
        self.init()
        new = path.parent / "tooling/factory/runtime/commands/dispatcher.py"
        self.assertFalse(new.exists())
        new.write_text("def decide(): return True\n")
        with self.assertRaisesRegex(Invalid, "drift"):
            self.claim("write-label")
        new.unlink()
        launcher = path.parent / "tooling/bin/cli"
        original = launcher.rename(launcher.with_suffix(".original"))
        launcher.symlink_to(original)
        with self.assertRaisesRegex(Invalid, "regular tooling file"):
            self.claim("write-label")
        launcher.unlink()
        original.rename(launcher)
        new.with_suffix(".txt").write_text("Local note")
        self.assertTrue(self.claim("write-label"))

    def test_configuration_rejects_shared_or_redirected_module_bytes(self) -> None:
        config = self.config_file(lambda c: None)
        package = config.parent / "tooling/factory"
        alias = package / "runtime/commands/alias.py"
        alias.hardlink_to(package / "paths.py")
        with self.assertRaisesRegex(Invalid, "regular tooling file"):
            load_config(config)
        alias.unlink()
        alias.symlink_to(package / "paths.py")
        with self.assertRaisesRegex(Invalid, "regular tooling file"):
            load_config(config)
        alias.unlink()
        (package / "alias").symlink_to(package / "runtime", target_is_directory=True)
        with self.assertRaisesRegex(Invalid, "Linked tooling directory"):
            load_config(config)

    def test_adapter_reference_resolves_and_is_frozen(self) -> None:
        self.assertEqual(self.config["profiles"]["middle-implementer-zcode"]["connection"], "zcode")
        adapter = str(ROOT / "adapters/acpx.md")
        self.assertIn(adapter, self.config["_files"])
        p = self.config_file(lambda c: c["models"]["terra"].update(adapter="missing"))
        with self.assertRaisesRegex(Invalid, "known adapter"):
            load_config(p)

    def test_acp_runtime_code_is_frozen_before_dispatch(self) -> None:
        path = self.config_file(lambda c: None)
        self.config = load_config(path)
        self.init()
        adapter = path.parent / "tooling/factory/adapters/acpx_adapter.py"
        self.assertIn(str(adapter.resolve()), self.config["_files"])
        adapter.write_text(adapter.read_text() + "\n# Changed transport implementation\n")
        before = self.ledger.read()
        with self.assertRaisesRegex(Invalid, "drift"):
            self.claim("write-label")
        self.assertEqual(before, self.ledger.read())

    def test_graph_uses_explicit_workspace_independent_of_cwd(self) -> None:
        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / "lib").symlink_to(self.root / "lib", target_is_directory=True)
        (self.root / "checks").mkdir()
        (foreign / "checks").symlink_to(self.root / "checks", target_is_directory=True)
        (registered,) = self.verification_commands
        self.register_checks(
            {**registered, "execution": {**registered["execution"], "cwd": "checks"}}
        )
        with patch.object(Path, "cwd", return_value=foreign):
            validate_graph(self.g, self.config, self.root)
            self.init()
            self.claim("write-label")
        self.assertEqual("reserved", self.ledger.read()["nodes"]["write-label"]["status"])

    def test_scope_rejects_existing_directory_before_init_and_revision(self) -> None:
        graph = deepcopy(self.g)
        graph["tasks"]["label"]["scope"].append("lib")
        with self.assertRaisesRegex(Invalid, "Scope must contain real files: lib"):
            validate_graph(graph, self.config, self.root)
        with self.assertRaisesRegex(Invalid, "Scope must contain real files: lib"):
            self.ledger.init(graph, self.config)
        self.assertFalse(has_current(self.ledger))

        self.init()
        before = self.ledger.read()
        graph = deepcopy(before["graph"])
        graph["tasks"]["label"]["scope"].append("lib")
        with self.assertRaisesRegex(Invalid, "Scope must contain real files: lib"):
            self.ledger.revise(graph, "directory is not a file")
        self.assertEqual(before, self.ledger.read())

    def test_future_scope_file_and_directory_ownership_are_accepted(self) -> None:
        self.g["tasks"]["label"]["scope"].append("lib/future.txt")
        self.g["nodes"][0]["owns"] = ["lib"]
        validate_graph(self.g, self.config, self.root)
        self.init()
        self.claim("write-label")

    def test_workspace_symlink_and_hardlink_are_rejected_from_other_cwd(self) -> None:
        foreign = self.root / "foreign"
        foreign.mkdir()
        (self.root / "alias").symlink_to(self.root / "lib", target_is_directory=True)
        graph = deepcopy(self.g)
        graph["tasks"]["label"]["scope"] = ["alias/example.dart"]
        with patch.object(Path, "cwd", return_value=foreign):
            with self.assertRaisesRegex(Invalid, "Symlink"):
                validate_graph(graph, self.config, self.root)
        import os

        os.link(self.root / "lib/example.dart", self.root / "lib/linked.dart")
        with self.assertRaisesRegex(Invalid, "Hardlinked"):
            validate_graph(self.g, self.config, self.root)

    def test_duplicate_profile_transport_is_rejected(self) -> None:
        p = self.config_file(
            lambda c: c["agent_workers"]["implementer"]["profiles"]["middle-implementer"].update(
                runner="native"
            )
        )
        with self.assertRaisesRegex(Invalid, r"agent_workers.*profiles.*extra field"):
            load_config(p)

    def test_malformed_capabilities_rejected(self) -> None:
        p = self.config_file(
            lambda c: c["agent_workers"]["implementer"]["capabilities"].update(edit="false")
        )
        with self.assertRaisesRegex(Invalid, r"capabilities.edit: .*boolean"):
            load_config(p)

    def test_strict_enforcement_blocks_before_dispatch(self) -> None:
        self.config["profiles"]["implementer"]["enforcement"] = "required"
        self.init()
        with self.assertRaisesRegex(Invalid, "BLOCKED_CAPABILITIES"):
            self.claim("write-label")
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "pending")

    def test_readonly_profile_cannot_claim_writer(self) -> None:
        self.config["profiles"]["implementer"]["capabilities"]["edit"] = False
        self.init()
        with self.assertRaisesRegex(Invalid, "forbids edits"):
            self.claim("write-label")

    def test_task_reviewer_repair_profile_cannot_write_product_scope(self) -> None:
        import yaml

        example = yaml.safe_load((ROOT / "factory.example.yaml").read_text())
        self.assertTrue(self.config["profiles"]["task-reviewer"]["capabilities"]["edit"])
        self.assertTrue(example["agent_workers"]["task-reviewer"]["capabilities"]["edit"])
        self.g["agents"]["author"] = {"role": "task-reviewer", "profile": "task-reviewer"}
        with self.assertRaisesRegex(Invalid, "Role outside Implement workflow: task-reviewer"):
            self.init()

    def test_packet_accepts_task_without_optional_dependencies(self) -> None:
        self.g["tasks"]["label"].pop("depends_on", None)
        self.init()
        self.claim("write-label")
        self.assertEqual({}, self.ledger.packet("write-label")["dependency_results"])

    def test_native_packet_includes_adapter_and_capabilities(self) -> None:
        self.init()
        self.claim("write-label")
        packet = self.ledger.packet("write-label")
        run = self.ledger.read()["run_id"]
        self.assertEqual(packet, self.ledger.packet("write-label"))
        [saved] = [
            a
            for a in sqlite_history_repository.listing(self.root, run)
            if a["kind"] == "inline-packet"
        ]
        exported = self.root / "inline.md"
        sqlite_history_repository.export(self.root, run, str(saved["path"]), exported)
        self.assertEqual(render(packet), exported.read_bytes())
        self.assertEqual(
            packet,
            self.ledger.history.document(
                self.root, run, str(saved["path"]), str(saved["sha256"]), "inline-packet"
            ),
        )
        self.assertEqual(packet["profile"]["adapter"], "codex")
        self.assertEqual(
            packet["model"]["id"],
            self.config["models"][self.config["profiles"]["implementer"]["model"]]["id"],
        )
        self.assertTrue(any("Codex worker adapter" in f["content"] for f in packet["instructions"]))
        self.assertTrue(any("Implementer contract" in f["content"] for f in packet["instructions"]))
        self.assertTrue(any("Fixture workspace" in f["content"] for f in packet["instructions"]))
        self.assertFalse(any(f["content"].startswith("# Router") for f in packet["instructions"]))

    def test_acp_packet_includes_adapter_and_policy(self) -> None:
        self.fake_acp()
        self.init()
        self.claim("write-label")
        result = prepare_prompt(self.ledger, "write-label")
        content = Path(result["prompt"]).read_text(encoding="utf-8")
        self.assertIn("ACP worker adapter", content)
        self.assertNotIn("# Router", content)
        self.assertIn("- capabilities", content)
        self.assertIn("- enforcement = instructions", content)

    def test_pilot_tool_packet_replaces_report_command_and_binds_transport(self) -> None:
        self.fake_acp()
        self.init()
        self.claim("write-label")
        prepared = prepare_prompt(self.ledger, "write-label", pilot_tool=True)
        content = Path(prepared["prompt"]).read_text(encoding="utf-8")
        self.assertIn("Use factory_dispatch with action submit_report", content)
        with self.assertRaisesRegex(ValueError, "Frozen pilot packet transport differs"):
            prepare_prompt(self.ledger, "write-label")

    def test_managed_verifier_prompt_freezes_exact_review_result_without_pilot_tool(self) -> None:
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

        result = {
            "snapshot_id": "a" * 64,
            "pipeline_status": "COMPLETE",
            "code_verdict": "APPROVE",
            "source_requirements": [{"id": "AC-01", "text": "Use the specified label"}],
        }
        processes = current_database().processes
        run = processes.create(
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
                    facts={"final": [{"result": result}, {"result": {**result, "findings": []}}]},
                ),
                revision=0,
            ),
        )
        reference, _ = versioned_report(run, 1)
        state = self.ledger.read()
        wrong_digest = reference.copy()
        wrong_digest["sha256"] = "0" * 64
        wrong_version = reference.copy()
        wrong_version["version"] = 2
        for candidate in (wrong_digest, wrong_version):
            state["review_bindings"] = {
                node: {
                    "key": "fixture",
                    "snapshot_id": reference["snapshot_id"],
                    "obligations": "fixture",
                    "report": candidate,
                }
            }
            overwrite(self.ledger, state)
            with self.assertRaisesRegex(Invalid, "does not match its accepted reference"):
                prepare_prompt(self.ledger, node, managed_linux=True)
            self.assertNotIn("packet_file", self.ledger.read()["nodes"][node])
        state["review_bindings"][node]["report"] = reference
        overwrite(self.ledger, state)

        prepared = prepare_prompt(self.ledger, node, managed_linux=True)
        frozen = self.stored_packet(node)
        self.assertEqual(frozen["review_report"], reference)
        self.assertEqual(frozen["review_report_result"], result)
        self.assertNotIn("review_report_command", frozen)
        prompt = Path(prepared["prompt"])
        content = prompt.read_bytes()
        self.assertEqual(content, render(frozen))
        with patch.object(processes, "get", side_effect=PermissionError("private Review database")):
            self.assertEqual(prepare_prompt(self.ledger, node, managed_linux=True), prepared)
            self.assertEqual(prompt.read_bytes(), content)
            native = implement_packet(state, node)
        self.assertEqual(native["review_report"], reference)
        self.assertIn("--version", native["review_report_command"])
        self.assertNotIn("review_report_result", native)

    def test_missing_router_is_rejected(self) -> None:
        for mutate in (lambda c: c.pop("router"), lambda c: c.update(router="missing.md")):
            with self.subTest(mutate=mutate):
                # config_file creates one copied bundle per test fixture.
                import shutil

                shutil.rmtree(self.root / "bundle", ignore_errors=True)
                path = self.config_file(mutate)
                with self.assertRaisesRegex(Invalid, "router"):
                    load_config(path)

    def test_configured_router_is_accepted_coordinator_reading(self) -> None:
        path = self.config_file(lambda c: c.update(router="workflow/alternate-router.md"))
        policy = path.parent / "workflow/alternate-router.md"
        policy.write_text("Distinct router policy")
        self.config = load_config(path)
        self.init()
        self.claim("write-label")
        packet = self.ledger.packet("write-label")
        self.assertFalse(
            any(f["content"] == "Distinct router policy" for f in packet["instructions"])
        )
        policy.write_text("Changed router policy")
        self.assertEqual(packet, self.ledger.packet("write-label"))

    def test_active_coordinator_reads_accepted_factory_and_project_text(self) -> None:
        path = self.config_file(lambda c: c.update(router="workflow/alternate-router.txt"))
        policy = path.parent / "workflow/alternate-router.txt"
        policy.write_text("Accepted router")
        profile = path.parent / "project/fixture.yaml"
        profile.write_text(
            profile.read_text()
            + "rules:\n  coordinator:\n  - id: local-coordinator\n"
            + "    file: local-instructions.txt\n"
            + "    for: {processes: [implement]}\n"
        )
        user = profile.parent / "local-instructions.txt"
        user.parent.mkdir(exist_ok=True)
        user.write_text("Accepted owner instructions", encoding="utf-8")
        self.config = load_config(path)
        self.init()
        policy.unlink()
        user.write_text("Replaced owner instructions", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("Candidate instructions")
        command = [*CLI, "workflow", "--workspace", str(self.root)]
        for args, accepted in (
            (["read-instructions", "-", "workflow/alternate-router.txt"], "Accepted router"),
            (["read-project"], "Fixture workspace."),
        ):
            result = subprocess.run(command + args, capture_output=True, text=True, check=True)
            self.assertIn(accepted, result.stdout)
            self.assertNotIn("Candidate instructions", result.stdout)
            if args == ["read-project"]:
                self.assertEqual(1, result.stdout.count("Accepted owner instructions"))
                self.assertNotIn("Replaced owner instructions", result.stdout)

    def test_cycle_and_duplicate_id_rejected(self) -> None:
        self.g["nodes"][0]["depends_on"] = ["accept-label"]
        with self.assertRaisesRegex(Invalid, "cycle"):
            validate_graph(self.g, self.config)
        self.g["nodes"][0]["depends_on"] = []
        self.g["nodes"].append(deepcopy(self.g["nodes"][0]))
        with self.assertRaisesRegex(Invalid, "Duplicate"):
            validate_graph(self.g, self.config)

    def test_solo_completion_and_explicit_review_requirement(self) -> None:
        self.init()
        self.complete()
        self.assertEqual("done", self.ledger.read()["nodes"]["accept-label"]["status"])
        required = deepcopy(self.g)
        required["tasks"]["label"]["independent_review"] = True
        with self.assertRaisesRegex(Invalid, "Missing independent Judge"):
            validate_graph(required, self.config, self.root)
        other = deepcopy(self.g)
        other["agents"]["author"] = {"role": "implementer", "profile": "implementer"}
        validate_graph(other, self.config, self.root)

    def test_non_low_risk_needs_independent_review(self) -> None:
        self.g["tasks"]["label"]["risk"] = "moderate"
        with self.assertRaisesRegex(Invalid, "requires review"):
            self.init()

    def test_missing_verify_or_wrong_order_rejected(self) -> None:
        self.g["nodes"][1]["depends_on"] = []
        self.g["nodes"][2]["depends_on"] = ["write-label", "verify-label"]
        with self.assertRaisesRegex(Invalid, "follow all writers"):
            self.init()

    def test_dependency_blocks_early_dispatch(self) -> None:
        self.init()
        with self.assertRaisesRegex(Invalid, "Dependencies"):
            self.ledger.verify("verify-label", "0" * 32)

    def test_source_path_edit_keeps_original_writer_source(self) -> None:
        (self.root / "request.md").write_text("source")
        self.g["sources"]["request"] = {
            "path": "request.md",
            "acceptance": self.g["sources"]["request"]["acceptance"],
        }
        self.init()
        (self.root / "request.md").write_text("different source")
        self.claim("write-label")
        self.assertEqual("source", self.ledger.packet("write-label")["source"]["snapshot"])

    def test_reintake_refreshes_source_also_used_as_reading(self) -> None:
        self.g["sources"]["request"]["path"] = "request.md"
        self.g["sources"]["request"].pop("text")
        self.g["nodes"][0]["read"] = ["request.md"]
        (self.root / "request.md").write_text("Original source")
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        before = self.ledger.read()
        (self.root / "request.md").write_text("Authorized new source")
        self.ledger.reintake(before["graph"], "Revised requirement", "user message")
        after = self.ledger.read()
        self.assertEqual("pending", after["nodes"]["write-label"]["status"])
        self.assertEqual(before["run_id"], after["run_id"])
        self.claim("write-label")
        packet = self.ledger.packet("write-label")
        self.assertEqual("Authorized new source", packet["source"]["snapshot"])
        self.assertIn("Authorized new source", [i["content"] for i in packet["instructions"]])
        self.assertNotIn("Original source", [i["content"] for i in packet["instructions"]])

    def test_unverified_model_cannot_bind(self) -> None:
        self.init()
        self.claim("write-label")
        with self.assertRaisesRegex(Invalid, "model differs"):
            self.ledger.bind("write-label", "h", "invented-model")

    def test_no_blind_redispatch(self) -> None:
        self.init()
        self.claim("write-label")
        self.ledger.unknown("write-label", "lost response")
        with self.assertRaisesRegex(Invalid, "Already dispatched"):
            self.claim("write-label")
        with self.assertRaisesRegex(Invalid, "Outstanding"):
            self.ledger.archive("cancelled", "cancel")

    def test_reconciled_result_does_not_repeat_side_effect(self) -> None:
        self.init()
        self.start("write-label")
        self.ledger.unknown("write-label", "lost response")
        before = self.ledger.read()
        with self.assertRaisesRegex(Invalid, "evidence"):
            self.ledger.resolve("write-label", "running", " \t ")
        self.assertEqual(self.ledger.read(), before)
        self.ledger.resolve("write-label", "running", "runtime result recovered")
        self.ledger.finish("write-label", self.report("write-label"))
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["attempt"], 1)

    def test_report_identity_and_bytes_checked(self) -> None:
        self.init()
        self.start("write-label")
        with self.assertRaisesRegex(Invalid, "identity"):
            self.ledger.finish("write-label", self.report("write-label", dispatch_id="old"))
        with self.assertRaisesRegex(Invalid, "file evidence"):
            self.ledger.finish("write-label", self.report("write-label", files={}))

    def test_missing_or_failed_verification_cannot_pass(self) -> None:
        (registered,) = self.verification_commands
        self.register_checks(
            {
                **registered,
                "execution": {
                    **registered["execution"],
                    "argv": [sys.executable, "-c", "raise SystemExit(1)"],
                },
            }
        )
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            self.ledger.accept("accept-label")
        self.assertEqual(0, self.ledger.read()["nodes"]["verify-label"]["attempt"])
        verification = self.verify()
        self.assertEqual("FAIL", verification["outcome"])
        with self.assertRaisesRegex(Invalid, "Required work not done"):
            self.ledger.accept("accept-label")

    def test_acceptance_rejects_later_write(self) -> None:
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        self.assertEqual("PASS", self.verify("verify-label")["outcome"])
        (self.root / "lib/example.dart").write_text("changed later")
        with self.assertRaisesRegex(Invalid, "stale engine verification|invalidated"):
            self.ledger.accept("accept-label")

    def test_retry_preserves_budget_and_invalidates_dependents(self) -> None:
        cast(ExecutionPolicy, self.config["execution"])["max_repairs"] = 1
        self.init()
        self.start("write-label")
        self.ledger.finish(
            "write-label", self.report("write-label", "FAIL", stage_result="FAIL_CODE")
        )
        self.ledger.retry("write-label", "tests", "real failing test", "writer terminal")
        selected = self.ledger.read()
        self.assertEqual(selected["nodes"]["accept-label"]["status"], "pending")
        self.assertEqual(0, RepairBudget(selected, "label").used)
        self.start("write-label")
        self.ledger.finish(
            "write-label", self.report("write-label", "FAIL", stage_result="FAIL_CODE")
        )
        self.ledger.retry("write-label", "tests", "same issue", "writer terminal")
        stopped = self.ledger.read()
        self.assertEqual(1, RepairBudget(stopped, "label").used)
        self.assertTrue(stopped["escalation_stops"]["label"]["budget_exhausted"])
        self.assertEqual("blocked", stopped["nodes"]["write-label"]["status"])

    def test_completed_archive_consumes_each_result_once_even_after_manual_ack(self) -> None:
        self.init()
        self.complete()
        state = self.ledger.read()
        self.ledger.acknowledge_result("write-label", state["nodes"]["write-label"]["dispatch_id"])
        self.ledger.archive("completed", "done")
        self.ledger.archive("completed", "done")
        archived = self.ledger.read()
        expected = sorted(state["report_index"])
        self.assertEqual(expected, sorted(archived["processed_results"]))
        self.assertEqual(
            expected,
            sorted(
                e["dispatch_id"] for e in archived["events"] if e["event"] == "result_acknowledged"
            ),
        )

    def test_history_survives_cleanup_and_unknown_file_is_preserved(self) -> None:
        self.init()
        self.complete()
        unknown = self.ledger.dir / "someone-elses-file.md"
        unknown.write_text("keep")
        history = Path(self.ledger.archive("completed", "done"))
        self.ledger.clean()
        self.assertTrue(history.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(has_current(self.ledger))

    def test_archive_retry_after_interrupted_terminal_state_write(self) -> None:
        run_id = self.init()["run_id"]
        self.complete()
        with (
            patch(
                "factory.database.sqlite.sqlite_teacher_job_repository.insert_event",
                side_effect=OSError("interrupted"),
            ),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.ledger.archive("completed", "done")
        self.assertEqual("active", self.ledger.read()["status"])
        with sqlite_history_repository.database(self.root) as db:
            self.assertEqual([], db.execute("SELECT run_id FROM closed_runs").fetchall())
        self.assertEqual([], teacher.pending(self.root))
        restarted = Ledger(self.root)
        path = restarted.archive("completed", "done")
        self.assertEqual(str(self.root.resolve() / workflow_db.DATABASE), path)
        reopened = Ledger(self.root)
        self.assertEqual(path, reopened.archive("completed", "done"))
        with self.assertRaisesRegex(Invalid, "Terminal history is immutable"):
            reopened.archive("completed", "changed summary")
        state = reopened.read()
        self.assertEqual([state["final_teacher_event"]], teacher.pending(self.root))
        event = teacher.read_event(self.root, state["final_teacher_event"])
        self.assertEqual((run_id, workflow_db.DATABASE), (event.incident, event.source))
        reopened.clean()
        with sqlite_history_repository.database(self.root) as db:
            self.assertEqual([(run_id,)], db.execute("SELECT run_id FROM closed_runs").fetchall())
        self.assertEqual("completed", read_task(self.root, "label", run_id=run_id)["run_status"])

    def test_archive_preserves_adapter_reference_on_close_and_retry(self) -> None:
        run_id = self.init()["run_id"]
        self.complete()
        archive = ArchiveReference(f"urn:run:{run_id}", f"archive://history/{run_id}")
        store = Mock(spec_set=sqlite_run_repository, wraps=sqlite_run_repository)
        store.reference.return_value = archive
        self.assertEqual(
            archive.location, Ledger(self.root, runs=store).archive("completed", "done")
        )
        store.reference.assert_called_once_with(self.ledger.root, run_id)
        state = self.ledger.read()
        self.assertEqual(archive.source, state["archive_path"])
        self.assertEqual(
            archive.source, teacher.read_event(self.root, state["final_teacher_event"]).source
        )
        store.reference.reset_mock()
        reopened = Ledger(self.root, runs=store)
        self.assertEqual(archive.location, reopened.archive("completed", "done"))
        store.reference.assert_called_once_with(reopened.root, run_id, stored_source=archive.source)
        store.commit_archive.assert_called_once()

    def test_memory_reads_task_from_the_requested_run_after_cleanup(self) -> None:
        archived_id = self.init()["run_id"]
        self.complete()
        saved_steps = self.ledger.read()["nodes"]
        self.ledger.archive("completed", "done")
        self.ledger.clean()
        archived_inventory = sqlite_history_repository.inventory(self.root, archived_id)
        before_next_run = read_task(self.root, "label", run_id=archived_id)
        self.assertEqual(before_next_run["run_id"], archived_id)
        self.assertEqual(before_next_run["run_status"], "completed")
        self.assertEqual(
            set(before_next_run["steps"]), {"write-label", "verify-label", "accept-label"}
        )
        for node_id in ("write-label", "verify-label"):
            step = before_next_run["steps"][node_id]
            self.assertEqual(step["status"], "done")
            self.assertEqual(step["dispatch_id"], saved_steps[node_id]["dispatch_id"])
            if node_id == "write-label":
                self.assertEqual(step["report"], saved_steps[node_id]["report"])
            else:
                self.assertNotIn("report", step)
                archive_state = self.ledger.history.archived_state(self.root, archived_id)
                self.assertEqual(
                    saved_steps[node_id]["engine_verification"],
                    archive_state["nodes"][node_id]["engine_verification"],
                )
        self.assertEqual(before_next_run["steps"]["accept-label"]["status"], "done")

        active_id = self.init()["run_id"]
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label", summary="New run"))
        state = self.ledger.read()
        finding: FindingRecord = {
            "id": "REV-1",
            "status": "open",
            "blocking": True,
            "owner_role": "implementer",
            "owner_node_id": "write-label",
            "summary": "Current run finding",
            "evidence": "Inspected change",
            "history": [],
        }
        state["review_findings"] = {
            "label": {
                "REV-1": {**finding, "id": "REV-1", "status": "open"},
                "REV-2": {**finding, "id": "REV-2", "status": "fixed"},
            }
        }
        self.ledger.save(state, "fixture_findings")
        active_bytes = record_bytes(self.ledger)

        active = read_task(self.root, "label", run_id=None)
        archived = read_task(self.root, "label", run_id=archived_id)
        self.assertEqual(active["run_id"], active_id)
        self.assertEqual(active["steps"]["write-label"]["report"]["summary"], "New run")
        self.assertEqual(list(active["open_findings"]), ["REV-1"])
        self.assertEqual(active["open_findings"]["REV-1"]["status"], "open")
        self.assertEqual(archived["run_id"], archived_id)
        self.assertEqual(archived["run_status"], "completed")
        self.assertEqual(archived, before_next_run)
        self.assertEqual(archived["open_findings"], {})
        self.assertEqual(record_bytes(self.ledger), active_bytes)
        self.assertEqual(
            sqlite_history_repository.inventory(self.root, archived_id), archived_inventory
        )

    def test_factory_ancestor_symlink_rejected_before_lock_or_read(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / ".factory").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(Invalid, "Symlink"):
            with self.ledger.locked():
                pass
        self.assertFalse((outside / "memory").exists())
        with self.assertRaisesRegex(Invalid, "Symlink"):
            self.ledger.read()

    def test_memory_evidence_resolution_is_safe(self) -> None:
        evidence = self.root / ".factory/memory/history/run-example/evidence.txt"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("saved evidence", encoding="utf-8")
        reference = ".factory/memory/history/run-example/evidence.txt"
        self.assertEqual(resolve_evidence(self.root, reference).read_text(), "saved evidence")
        with self.assertRaises(Invalid):
            resolve_evidence(self.root, ".factory/memory/../outside")
        with self.assertRaises(Invalid):
            resolve_evidence(self.root, ".factory/memory/history/missing")
        evidence.unlink()
        evidence.symlink_to(self.root / "lib/example.dart")
        with self.assertRaises(Invalid):
            resolve_evidence(self.root, reference)

    def test_memory_distinguishes_missing_run_task_and_invalid_state(self) -> None:
        with self.assertRaisesRegex(Invalid, "Run not found"):
            read_task(self.root, "label", run_id=None)
        self.init()
        with self.assertRaisesRegex(Invalid, "Unknown task"):
            read_task(self.root, "unknown", run_id=None)
        with self.assertRaisesRegex(Invalid, "single run ID"):
            read_task(self.root, "label", run_id="../other")
        with self.assertRaisesRegex(Invalid, "single run ID"):
            read_task(self.root, "label", run_id="run-\0")
        overwrite(self.ledger, {"status": "invalid"})
        with self.assertRaises(Invalid):
            read_task(self.root, "label", run_id=None)

    def test_cleanup_requires_saved_history(self) -> None:
        self.init()
        self.complete()
        ref = self.ledger.read()["nodes"]["write-label"]["report_ref"]
        self.ledger.archive("completed", "done")
        with sqlite_history_repository.database(self.root) as db:
            db.execute(
                "DELETE FROM artifacts WHERE run_id=? AND path=?", (ref["run_id"], ref["path"])
            )
        with self.assertRaisesRegex(Invalid, "Missing or changed artifact"):
            self.ledger.clean()
        self.assertTrue(has_current(self.ledger))

    def test_archive_failure_keeps_state(self) -> None:
        self.init()
        self.complete()
        (self.root / ".factory/memory/history").rename(self.root / "saved-history")
        (self.root / ".factory/memory/history").symlink_to(
            self.root / "lib", target_is_directory=True
        )
        with self.assertRaisesRegex(Invalid, "stale engine verification"):
            self.ledger.archive("completed", "done")
        self.assertEqual(self.ledger.read()["status"], "active")

    def test_bound_graph_rejects_untracked_revisions_before_persisting(self) -> None:
        checksum = "a" * 64
        self.ledger.init(self.g, self.config, pilot_bundle_sha256=checksum)
        before = self.ledger.read()
        binding = Binding(
            run_id=before["run_id"],
            workspace=str(self.root),
            config_path=self.config["_path"],
            task="factory-pilot:sha256:" + checksum,
            mode="worktree",
            pilot_bundle_sha256=checksum,
        )
        validate_pilot_journal(before, binding)
        with self.assertRaisesRegex(Invalid, "bound graph"):
            self.ledger.expand_scope("label", ["lib/extra.dart"], "Widen after binding")
        self.assertEqual(before, self.ledger.read())
        graph = deepcopy(before["graph"])
        graph["nodes"].reverse()
        self.ledger._revise_managed_correction(graph, "Recorded reassignment order")
        after = self.ledger.read()
        self.assertEqual(before["revision"] + 1, after["revision"])
        validate_pilot_journal(after, binding)

    def test_graph_revision_preserves_locked_task(self) -> None:
        s = self.init()
        changed = deepcopy(s["graph"])
        changed["tasks"]["label"]["outcome"] = "different"
        with self.assertRaisesRegex(Invalid, "locked tasks"):
            self.ledger.revise(changed, "changed mind")

    def test_diagram_has_one_lifeline_per_agent(self) -> None:
        rendered = diagram(self.init())
        self.assertEqual(rendered.count("participant A1"), 1)
        self.assertIn("sequenceDiagram", rendered)
        self.assertIn("participant T as Teacher", rendered)
        self.assertLess(
            rendered.rindex("accept-label"), rendered.index("O->>T: Final Teacher review (planned)")
        )

    def test_implementer_cannot_execute_tests_despite_resource_reservation(self) -> None:
        self.g["nodes"][0]["resources"] = ["project-checks"]
        self.init()
        self.start("write-label")
        with self.assertRaisesRegex(Invalid, "Unknown assigned command"):
            self.ledger.run_check("write-label", "behavior")
        self.ledger.finish("write-label", self.report("write-label", checks=[]))
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "done")

    def test_implementer_handoff_needs_no_verification_receipts(self) -> None:
        self.g["agents"]["author"] = {"role": "implementer", "profile": "implementer"}
        self.require_fixture_review()
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "done")

    def test_implementer_cannot_supply_independent_observation(self) -> None:
        self.require_fixture_review()
        check = {
            "id": "judge-observation",
            "kind": "observation",
            "assessor": "judge",
            "category": "acceptance",
            "criteria": ["AC-01"],
            "method": "Observe label",
        }
        self.g["tasks"]["label"]["required_checks"].append(check)
        self.g["nodes"][0]["required_check_ids"] = ["judge-observation"]
        with self.assertRaisesRegex(Invalid, "Required checks need project-checks"):
            self.init()

    def test_worker_cannot_submit_an_engine_approval(self) -> None:
        self.init()
        node = "write-label"
        self.start(node)
        before = self.ledger.read()
        for extra in (
            {"stage_result": "APPROVAL_REQUIRED"},
            {
                "approval_request": {
                    "action": "update-example",
                    "execution_id": "other",
                    "files": {"lib/example.dart": "a" * 64},
                    "evidence": "proposed",
                }
            },
        ):
            report = self.report(node, "BLOCKED", **extra)
            draft = dict(report)
            del draft["files"]
            with self.assertRaisesRegex(Invalid, "request-approval"):
                self.ledger.prepare_report(node, draft, [], submit=True)
            with self.assertRaisesRegex(Invalid, "request-approval"):
                self.ledger.finish(node, report)
            self.assertEqual(before, self.ledger.read())
        self.ledger.finish(node, self.report(node))
        self.assertEqual(self.ledger.read()["nodes"][node]["status"], "done")

    def test_blocked_implementer_can_report_without_test_receipts(self) -> None:
        self.g["agents"]["author"] = {"role": "implementer", "profile": "implementer"}
        self.g["nodes"][0]["resources"] = ["project-checks"]
        self.require_fixture_review()
        self.init()
        self.start("write-label")
        report = self.report("write-label", "BLOCKED", checks=[])
        self.ledger.finish("write-label", report)
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "blocked")

    def test_native_and_acp_capacity_queues_fourth_independently(self) -> None:
        self.assertEqual(self.config["_limits"], {"native": 3, "acpx:zcode": 3})
        self.parallel_graph()
        for node in self.g["nodes"]:
            node["owns"] = []
        self.init()
        for i in [0, 1, 2, 4, 5, 6]:
            self.claim(f"worker{i}")
        for i in [3, 7]:
            with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                self.claim(f"worker{i}")
        self.ledger.unknown("worker0", "lost response")
        with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
            self.claim("worker3")

    def test_overlapping_writers_blocked(self) -> None:
        self.parallel_graph()
        self.g["nodes"][1]["owns"] = self.g["nodes"][0]["owns"]
        self.init()
        self.claim("worker0")
        with self.assertRaisesRegex(Invalid, "QUEUED_OWNERSHIP"):
            self.claim("worker1")

    def test_native_session_cannot_be_reassigned_to_other_agent(self) -> None:
        self.parallel_graph()
        for node in self.g["nodes"]:
            node["owns"] = []
        self.init()
        self.start("worker0", "shared")
        self.claim("worker1")
        with self.assertRaisesRegex(Invalid, "different logical agent"):
            self.ledger.bind("worker1", "shared", "gpt-6.1-sol")

    def test_requested_acp_name_belongs_to_one_agent_before_bind(self) -> None:
        state = self.init()
        sessions = RunSessions(state)
        name = sessions.acp_name("author")
        sessions.request_acp_creation("author")
        requested = deepcopy(state)
        with self.assertRaisesRegex(Invalid, "different agent or epoch"):
            sessions.bind("reviewer", name, "fixture-model", expected_model=None)
        self.assertEqual(state, requested)
        sessions.bind("author", name, "fixture-model", expected_model=None)
        self.assertEqual(state["handle_owners"][name], "author")

    def test_acp_request_rejects_shared_physical_session(self) -> None:
        state = self.init()
        sessions = RunSessions(state)
        name = sessions.acp_name("author")
        state["sessions"]["reviewer"] = {"handle": name, "model": "fixture-model"}
        before = deepcopy(state)
        with self.assertRaisesRegex(Invalid, "Physical session shared"):
            sessions.request_acp_creation("author")
        self.assertEqual(state, before)

    def transport(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Keep real child-process/output behavior without requiring a POSIX shell.
        self.assertEqual(str(Path(sys.executable).resolve()), argv[0])
        script = f"print('fixture transport only'); raise SystemExit({self.transport_exit_code})"
        return subprocess.run([sys.executable, "-c", script, *argv[1:]], text=True, **kwargs)

    def test_registry_merge_preserves_other_settings(self) -> None:
        self.fake_acp()
        target = self.root / ".acpxrc.json"
        original = json.dumps({"ttl": 47, "agents": {"other": {"argv": ["other"]}}})
        target.write_text(original)
        preview = install_connection(self.config, self.root, "zcode", dry_run=True)
        self.assertTrue(preview.pop("would_write"))
        self.assertFalse((self.root / ".factory/memory/state/acpx-setup.lock").exists())
        self.assertEqual(target.read_text(), original)
        self.assertEqual(install_connection(self.config, self.root, "zcode"), preview)
        self.assertFalse(
            install_connection(self.config, self.root, "zcode", dry_run=True)["would_write"]
        )
        current = read_json(self.root / ".acpxrc.json")
        self.assertEqual(current["ttl"], 47)
        self.assertIn("other", current["agents"])
        current["agents"]["zcode"] = {"argv": ["different"]}
        (self.root / ".acpxrc.json").write_text(json.dumps(current))
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(Invalid, "alias differs"):
                install_connection(self.config, self.root, "zcode", dry_run=dry_run)

    def test_connection_cannot_silently_ignore_mcp_or_environment_settings(self) -> None:
        for field in ("env", "mcpServers", "mcp_config"):
            # Validate each fresh serialized fixture, without adapter-derived keys.
            def mutate(c: dict[str, Any], field: str = field) -> None:
                c["acpx"]["connections"]["zcode"][field] = {}

            path = self.config_file(mutate)
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(Invalid, r"acpx.connections.\*.*extra field"),
            ):
                load_config(path)
            import shutil

            shutil.rmtree(path.parent)

    def test_connection_args_must_not_be_a_shell_string(self) -> None:
        path = self.config_file(
            lambda c: c["acpx"]["connections"]["zcode"].update(args="server --option")
        )
        with self.assertRaisesRegex(Invalid, r"args: .*list"):
            load_config(path)

    def test_acp_command_preserves_provider_qualified_model_id(self) -> None:
        self.fake_acp()
        state = self.init()
        command = build_command(state, "write-label", "create")
        self.assertEqual(command[command.index("--model") + 1], r"builtin:zai-coding-plan\GLM-5.3")

    def test_prompt_contains_instruction_content_and_no_blanket_approval(self) -> None:
        self.fake_acp()
        self.init()
        self.claim("write-label")
        prepared = prepare_prompt(self.ledger, "write-label")
        self.assertIn("Implementer contract", Path(prepared["prompt"]).read_text(encoding="utf-8"))
        self.assertNotIn("--approve-all", prepared["prompt_argv"])
        self.assertIn("--non-interactive-permissions", prepared["prompt_argv"])

    def test_approve_all_requires_explicit_choice_of_workspace(self) -> None:
        self.fake_acp()
        self.config["acpx"]["connections"]["zcode"]["permissions"] = "approve-all"
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        with self.assertRaisesRegex(Invalid, "requires an explicit execution.workspace"):
            prepare_prompt(self.ledger, "write-label")
        with self.assertRaisesRegex(Invalid, "requires an explicit execution.workspace"):
            run_operation(self.ledger, "write-label", "create", run=self.transport)
        self.assertNotIn("acp_created", self.ledger.read())

    def test_approve_all_allows_explicit_shared_workspace(self) -> None:
        self.fake_acp()
        self.config["acpx"]["connections"]["zcode"]["permissions"] = "approve-all"
        self.config["execution"]["workspace"] = "shared"
        self.init()
        self.claim("write-label")
        argv = prepare_prompt(self.ledger, "write-label")["prompt_argv"]
        self.assertIn("--approve-all", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], str(self.ledger.root))

    def test_acp_poll_outputs_survive_repeated_calls_and_archive(self) -> None:
        self._check_acp_poll_history("write-label")

    def test_acp_poll_history_with_long_node_id(self) -> None:
        node_id = "a" * 161
        self.g["nodes"][0]["id"] = node_id
        for node in self.g["nodes"]:
            node["depends_on"] = [
                node_id if dep == "write-label" else dep for dep in node["depends_on"]
            ]
        self._check_acp_poll_history(node_id)

    def _check_acp_poll_history(self, node_id: str) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim(node_id)
        responses = iter(("ready", "idle"))

        def poll(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            kwargs["stdout"].write(next(responses))
            return subprocess.CompletedProcess(argv, 0)

        results = [run_operation(self.ledger, node_id, "show", run=poll) for _ in range(2)]
        paths = [result["stdout"] for result in results]
        self.assertEqual(len(set(paths)), 2)
        self.assertEqual(
            [Path(path).read_text(encoding="utf-8") for path in paths], ["ready", "idle"]
        )
        events = [
            event
            for event in self.ledger.read()["events"]
            if event["event"] == "transport_returned"
        ]
        refs = [result["stdout_ref"] for result in results]
        self.assertEqual([event["stdout"] for event in events], refs)
        run = results[0]["run_id"]
        name = results[0]["session"]
        self.ledger.unknown(node_id, "poll complete")
        self.ledger.resolve(node_id, "blocked", "transport stopped")
        usage = {
            "cwd": str(self.ledger.root),
            "name": name,
            "acpxRecordId": "fixture-record",
            "acpSessionId": "fixture-session",
            "messages": ["private content"],
            "request_token_usage": {"request-1": {"input_tokens": 8, "output_tokens": 0}},
            "cumulative_cost": {"amount": 0.25, "currency": "USD"},
        }
        probe = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(usage)))
        self.ledger.archive("cancelled", "poll history", probe=probe)
        self.ledger.archive("cancelled", "poll history", probe=probe)
        probe.assert_called_once()
        self.assertEqual(probe.call_args.kwargs["cwd"], str(self.ledger.root))
        self.ledger.clean()
        self.assertTrue(all(not Path(path).exists() for path in paths))
        restored = self.root / "restored"
        target = restored / workflow_db.DATABASE
        target.parent.mkdir(parents=True)
        shutil.copyfile(self.root / workflow_db.DATABASE, target)
        self.assertEqual(
            [sqlite_history_repository.member(restored, run, ref).decode() for ref in refs],
            ["ready", "idle"],
        )
        with workflow_db.database(restored) as db:
            self.assertEqual(
                db.execute(
                    "SELECT session_name, collection, cost_amount, cost_currency FROM acpx_sessions"
                ).fetchall(),
                [(name, "ok", 0.25, "USD")],
            )
            self.assertEqual(
                db.execute(
                    "SELECT request_id, input_tokens, output_tokens, thought_tokens FROM acpx_request_usage"
                ).fetchall(),
                [("request-1", 8, 0, None)],
            )
            self.assertEqual(
                db.execute("SELECT node_id,dispatch_id FROM acpx_attempts").fetchall(),
                [(node_id, results[0]["dispatch_id"])],
            )
        projection = sqlite_history_repository.member(
            restored, run, f".factory/memory/history/{run}/usage.acpx.json"
        )
        self.assertNotIn(b"private content", projection)

    def test_interrupted_transport_preserves_partial_output_and_excludes_live_archive(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")

        def stop(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            kwargs["stderr"].write("partial diagnostic")
            self.ledger.unknown("write-label", "reconciling")
            self.ledger.resolve("write-label", "blocked", "stopped")
            with self.assertRaisesRegex(Invalid, "locked"):
                self.ledger.archive("cancelled", "stopped")
            raise OSError("process interrupted")

        with self.assertRaisesRegex(OSError, "process interrupted"):
            run_operation(self.ledger, "write-label", "show", run=stop)
        state = self.ledger.read()
        final = state["events"][-1]
        self.assertEqual(final["event"], "transport_interrupted")
        self.ledger.archive("cancelled", "stopped")
        self.ledger.clean()
        self.assertEqual(
            sqlite_history_repository.member(self.root, state["run_id"], final["stderr"]),
            b"partial diagnostic",
        )
        rows = sqlite_history_repository.listing(self.root, state["run_id"])
        self.assertTrue(
            any(
                row["path"] == final["stderr"]
                and row["dispatch_id"] == final["dispatch_id"]
                and row["kind"] == "stderr"
                for row in rows
            )
        )

    def test_archive_waits_for_acpx_writer_after_adapter_is_killed(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        state = self.init()
        self.claim("write-label")
        child = self.root / "writer.py"
        child.write_text(
            "import os, time\n"
            "from pathlib import Path\n"
            "os.write(1, b'early\\n')\n"
            "Path('ready').touch()\n"
            "deadline = time.monotonic() + 45\n"
            "while not Path('release').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "os.write(1, b'late\\n')\n"
            "os.write(2, b'last diagnostic')\n",
            encoding="utf-8",
        )
        adapter = (
            "import subprocess, sys\n"
            "from factory.adapters.acpx_adapter import run_operation\n"
            "from factory.runtime.workflow import Ledger\n"
            "def run(argv, **kwargs):\n"
            "    return subprocess.run([sys.executable, 'writer.py'], **kwargs)\n"
            "run_operation(Ledger(sys.argv[1]), 'write-label', 'show', run=run)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", adapter, str(self.root)], cwd=_TOOLS.parent
        ) as parent:
            try:
                deadline = time.monotonic() + 30
                while not (self.root / "ready").exists():
                    self.assertIsNone(parent.poll(), "Adapter exited before starting ACPX")
                    self.assertLess(time.monotonic(), deadline, "ACPX did not start")
                    time.sleep(0.02)
                parent.kill()
                parent.wait(timeout=10)
                self.ledger.unknown("write-label", "adapter exited")
                self.ledger.resolve("write-label", "blocked", "session reconciled")
                with self.assertRaisesRegex(Invalid, "locked by a writer"):
                    self.ledger.archive("cancelled", "stopped")
            finally:
                (self.root / "release").touch()
                if parent.poll() is None:
                    parent.kill()
        deadline = time.monotonic() + 15
        while True:
            try:
                self.ledger.archive("cancelled", "stopped")
                break
            except Invalid as exc:
                if "locked by a writer" not in str(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        self.ledger.clean()
        items = sqlite_history_repository.listing(self.root, state["run_id"])
        for kind, expected in (("stdout", b"early\nlate\n"), ("stderr", b"last diagnostic")):
            name = next(str(item["path"]) for item in items if item["kind"] == kind)
            self.assertEqual(
                sqlite_history_repository.member(self.root, state["run_id"], name), expected
            )

    def test_return_with_descendant_holding_stderr_keeps_evidence_pending(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        state = self.init()
        self.claim("write-label")
        with ExitStack() as children:

            def spawn(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                process = children.enter_context(
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-c",
                            "import sys; sys.stdin.read(); sys.stderr.write('tail')",
                        ],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=kwargs["stderr"],
                    )
                )
                assert process.stdin is not None
                children.callback(process.stdin.close)
                return subprocess.CompletedProcess(argv, 0)

            with self.assertRaisesRegex(Invalid, "locked by a writer"):
                run_operation(self.ledger, "write-label", "show", run=spawn)
            request = self.ledger.read()["events"][-1]
            self.assertEqual(request["event"], "transport_requested")
            self.ledger.unknown("write-label", "reconciling")
            self.ledger.resolve("write-label", "blocked", "session reconciled")
            with self.assertRaisesRegex(Invalid, "locked by a writer"):
                self.ledger.archive("cancelled", "stopped")
        self.ledger.archive("cancelled", "stopped")
        self.ledger.clean()
        self.assertEqual(
            sqlite_history_repository.member(self.root, state["run_id"], request["stderr"]), b"tail"
        )

    def test_late_create_failure_preserves_reconciled_dispatch(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")

        def late_failure(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            kwargs["stderr"].write("late failure")
            self.ledger.unknown("write-label", "reconciling")
            with self.assertRaisesRegex(Invalid, "locked"):
                self.ledger.resolve("write-label", "blocked", "verified termination")
            return subprocess.CompletedProcess(argv, 2)

        result = run_operation(self.ledger, "write-label", "create", run=late_failure)
        self.assertEqual(result["exit_code"], 2)
        self.assertIn("session", result)
        self.assertNotIn("stale", result)
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "unknown")
        self.ledger.resolve("write-label", "blocked", "verified termination")
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "blocked")
        self.ledger.archive("cancelled", "stopped")
        self.ledger.clean()
        self.assertEqual(
            sqlite_history_repository.member(self.root, result["run_id"], result["stderr_ref"]),
            b"late failure",
        )

    def test_prompt_return_never_marks_node_passed(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        prepared = prepare_prompt(self.ledger, "write-label")
        run_operation(self.ledger, "write-label", "create", run=self.transport)
        self.ledger.bind(
            "write-label",
            prepared["session"],
            self.config["models"]["glm-5-3"]["id"] or "fixture-default",
        )
        packet_path = Path(prepared["prompt"])
        frozen = packet_path.read_bytes()
        self.assertEqual(frozen, frozen.strip())
        packet_path.unlink()
        prepare_prompt(self.ledger, "write-label")
        self.assertEqual(frozen, packet_path.read_bytes())
        self.assertEqual(prepare_prompt(self.ledger, "write-label")["prompt"], str(packet_path))
        packet_path.write_bytes(frozen + b" ")
        with self.assertRaisesRegex(Invalid, "Packet digest mismatch"):
            run_operation(self.ledger, "write-label", "prompt", run=self.transport)
        packet_path.write_bytes(frozen)
        with self.ledger.locked():
            state = self.ledger.read()
            state["revision"] += 1
            self.ledger.save(state, "test_revision_changed")
        with self.assertRaisesRegex(Invalid, "Stale packet identity"):
            run_operation(self.ledger, "write-label", "prompt", run=self.transport)
        with self.ledger.locked():
            state = self.ledger.read()
            state["revision"] -= 1
            self.ledger.save(state, "test_revision_restored")

        def capture(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[-2:], ["--file", str(packet_path)])
            read_file = (
                "import pathlib, sys; "
                "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())"
            )
            return subprocess.run([argv[0], "-c", read_file, *argv[1:]], **kwargs)

        result = run_operation(self.ledger, "write-label", "prompt", run=capture)
        self.assertEqual(Path(result["stdout"]).read_bytes(), frozen)
        self.assertEqual(result["gate"], "NOT_EVALUATED")
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "running")
        with self.assertRaisesRegex(Invalid, "already submitted"):
            run_operation(self.ledger, "write-label", "prompt", run=self.transport)
        seen = self.ledger.read()["events"]
        replay = run_operation(
            self.ledger,
            "write-label",
            "prompt",
            run=self.transport,
            expected_dispatch=result["dispatch_id"],
        )
        self.assertEqual(replay, {**result, "replayed": True})
        self.assertEqual(self.ledger.read()["events"], seen)

    def test_confirmed_acp_non_delivery_allows_same_dispatch_to_send(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        prepared = prepare_prompt(self.ledger, "write-label")
        run_operation(self.ledger, "write-label", "create", run=self.transport)
        self.ledger.bind(
            "write-label",
            prepared["session"],
            self.config["models"]["glm-5-3"]["id"] or "fixture-default",
        )
        dispatch = prepared["dispatch_id"]
        deliveries = 0

        def unavailable(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1)

        def deliver(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            nonlocal deliveries
            deliveries += 1
            return subprocess.CompletedProcess(argv, 0)

        rejected = run_operation(
            self.ledger, "write-label", "prompt", run=unavailable, expected_dispatch=dispatch
        )
        self.assertEqual(rejected["exit_code"], 1)
        with self.assertRaisesRegex(Invalid, "uncertain turn|Confirm session"):
            run_operation(
                self.ledger, "write-label", "prompt", run=deliver, expected_dispatch=dispatch
            )
        self.assertEqual(deliveries, 0)
        self.ledger.resolve(
            "write-label",
            "not-received",
            "Fixture receiver confirms no prompt was accepted",
            expected_dispatch=dispatch,
        )
        accepted = run_operation(
            self.ledger, "write-label", "prompt", run=deliver, expected_dispatch=dispatch
        )
        self.assertEqual(accepted["exit_code"], 0)
        self.assertEqual(deliveries, 1)
        self.assertEqual(accepted["dispatch_id"], dispatch)

    def run_opencode_prompt_with_effort(
        self, set_exit_code: int
    ) -> tuple[dict[str, Any], dict[str, Any], list[list[str]]]:
        def configure(raw: dict[str, Any]) -> None:
            raw["acpx"]["command"] = sys.executable
            raw["acpx"]["connections"]["opencode"] = {
                "command": sys.executable,
                "args": ["acp"],
                "max_parallel_agents": 1,
            }
            raw["adapters"]["opencode"] = {
                **raw["adapters"]["zcode"],
                "harness": "opencode",
                "connection": "opencode",
            }
            raw["models"]["openrouter-glm"] = {
                "id": "openrouter/z-ai/glm-5.3",
                "effort": "max",
                "adapter": "opencode",
            }
            raw["agent_workers"]["implementer"]["profiles"]["implementer"].update(
                model="openrouter-glm"
            )

        self.config = load_config(self.config_file(configure))
        install_connection(self.config, self.root, "opencode")
        self.init()
        node = "write-label"
        self.claim(node)
        prepared = prepare_prompt(self.ledger, node)
        calls: list[list[str]] = []

        def fake_process(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cwd, self.root.resolve())
            self.assertFalse(check)
            self.assertFalse(stdout.closed)
            self.assertFalse(stderr.closed)
            calls.append(argv)
            return subprocess.CompletedProcess(argv, set_exit_code if "set" in argv else 0)

        run_operation(self.ledger, node, "create", run=fake_process)
        self.ledger.bind(node, prepared["session"], "openrouter/z-ai/glm-5.3")
        calls.clear()
        result = run_operation(self.ledger, node, "prompt", run=fake_process)
        return prepared, result, calls

    def test_opencode_sets_effort_before_prompt_in_the_same_session(self) -> None:
        prepared, result, calls = self.run_opencode_prompt_with_effort(set_exit_code=0)
        session = prepared["session"]
        self.assertEqual(
            [argv[-6:] for argv in calls],
            [
                ["opencode", "set", "effort", "max", "-s", session],
                ["opencode", "prompt", "-s", session, "--file", prepared["prompt"]],
            ],
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "running")

    def test_opencode_effort_failure_skips_prompt_and_leaves_attempt_unknown(
        self,
    ) -> None:
        prepared, result, calls = self.run_opencode_prompt_with_effort(set_exit_code=9)
        self.assertEqual(
            [argv[-6:] for argv in calls],
            [["opencode", "set", "effort", "max", "-s", prepared["session"]]],
        )
        self.assertEqual(result["exit_code"], 9)
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "unknown")

    def test_create_failure_is_unknown_and_cannot_be_recreated(self) -> None:
        self.fake_acp(code=2)
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        run_operation(self.ledger, "write-label", "create", run=self.transport)
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "unknown")
        with self.assertRaises(Invalid):
            run_operation(self.ledger, "write-label", "create", run=self.transport)

    def test_acpx_show_failure_preserves_terminal_json_rpc_reason(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        rpc = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32603,
                    "message": 'No named session "fixture-missing"',
                    "data": {"acpxCode": "RUNTIME", "origin": "cli"},
                },
            }
        )

        def transport(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[-3:-1], ["sessions", "show"])
            return subprocess.run(
                [sys.executable, "-c", f"print({rpc!r}); raise SystemExit(1)"], text=True, **kwargs
            )

        result = run_operation(self.ledger, "write-label", "show", run=transport)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["tool"], "ACPX")
        self.assertEqual(result["reason"], 'No named session "fixture-missing"')

    def test_argv_preserves_shell_metacharacters_as_one_argument(self) -> None:
        self.fake_acp()
        s = self.init()
        path = str(self.root / "prompt $(do-not-execute).md")
        argv = build_command(s, "write-label", "prompt", path)
        self.assertEqual(argv[-1], path)

    def test_noncanonical_and_symlink_ownership_rejected(self) -> None:
        self.g["nodes"][0]["owns"] = ["./lib/example.dart"]
        with self.assertRaisesRegex(Invalid, "Noncanonical"):
            self.init()
        (self.root / "alias").symlink_to(self.root / "lib", target_is_directory=True)
        with self.assertRaisesRegex(Invalid, "Symlink"):
            snapshot(self.root, ["alias/example.dart"])

    def test_source_hash_includes_selected_scope_and_normalizes_whitespace(self) -> None:
        a = lock_source(
            self.root,
            {
                "acceptance": self.g["sources"]["request"]["acceptance"],
                "text": "hello  \r\n",
                "selected_scope": "CAP-1",
            },
        )
        b = lock_source(
            self.root,
            {
                "acceptance": self.g["sources"]["request"]["acceptance"],
                "text": "hello\n",
                "selected_scope": "CAP-1",
            },
        )
        c = lock_source(
            self.root,
            {
                "acceptance": self.g["sources"]["request"]["acceptance"],
                "text": "hello\n",
                "selected_scope": "CAP-2",
            },
        )
        self.assertEqual(a["hash"], b["hash"])
        self.assertNotEqual(a["content_hash"], b["content_hash"])
        self.assertNotEqual(b["hash"], c["hash"])

    def test_prepared_source_hash_cannot_be_silently_relocked(self) -> None:
        self.g["sources"]["request"]["hash"] = "stale"
        with self.assertRaisesRegex(Invalid, "SOURCE_DRIFT"):
            self.init()

    def test_retired_physical_handle_cannot_be_rebound(self) -> None:
        self.require_fixture_review()
        self.init()
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        self.ledger.replace_session("author", "new context", "old writer terminal", "handoff")
        self.assertEqual("PASS", self.verify()["outcome"])
        self.claim("review-label")
        with self.assertRaisesRegex(Invalid, "Retired physical"):
            self.ledger.bind("review-label", "handle-author", "gpt-6.1-sol")

    def test_exhausted_failure_cannot_be_reopened_by_revision(self) -> None:
        cast(ExecutionPolicy, self.config["execution"])["max_repairs"] = 2
        self.init()
        self.start("write-label")
        self.ledger.finish(
            "write-label", self.report("write-label", "FAIL", stage_result="FAIL_CODE")
        )
        for _ in range(2):
            self.ledger.retry("write-label", "tests", "same failure", "terminal")
            self.start("write-label")
            self.ledger.finish(
                "write-label", self.report("write-label", "FAIL", stage_result="FAIL_CODE")
            )
        g = self.ledger.read()["graph"]
        g["nodes"][0]["read"] = ["AGENTS.md"]
        self.ledger.revise(g, "extra context")
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "blocked")
        self.ledger.retry("write-label", "tests", "same failure", "terminal")
        stopped = self.ledger.read()
        self.assertEqual(2, RepairBudget(stopped, "label").used)
        self.assertTrue(stopped["escalation_stops"]["label"]["budget_exhausted"])
        self.assertEqual("blocked", stopped["nodes"]["write-label"]["status"])

    def test_revision_extends_files_and_invalidates_finished_verification(self) -> None:
        self.init()
        self.complete()
        g = self.ledger.read()["graph"]
        g["tasks"]["label"]["scope"].append("lib/new.txt")
        self.ledger.revise(g, "discovered related generated file")
        self.assertEqual(self.ledger.read()["nodes"]["verify-label"]["status"], "pending")

    def test_revision_can_add_independent_review_without_changing_outcome(self) -> None:
        self.init()
        self.complete()
        g = self.ledger.read()["graph"]
        g["tasks"]["label"].update({"risk": "moderate", "independent_review": True})
        g["agents"]["reviewer"] = {"role": "judge", "profile": "judge"}
        g["nodes"].append(
            {
                "id": "review-label",
                "task": "label",
                "stage": "review",
                "agent": "reviewer",
                "depends_on": ["verify-label"],
                "owns": [],
                "resources": ["project-checks"],
            }
        )
        g["nodes"][2]["depends_on"] = ["review-label"]
        self.ledger.revise(g, "new risk needs independent review")
        self.assertEqual(self.ledger.read()["nodes"]["accept-label"]["status"], "pending")

    def test_unbound_failed_creation_can_change_epoch_after_reconciliation(self) -> None:
        self.fake_acp(code=2)
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")
        old = run_operation(self.ledger, "write-label", "create", run=self.transport)["session"]
        self.ledger.resolve("write-label", "blocked", "fixture process exited, no backend session")
        self.ledger.replace_session(
            "author", "failed creation", "terminal verified", "no work done"
        )
        self.ledger.retry("write-label", "recovery", "creation failed", "terminal verified")
        self.claim("write-label")
        before = self.ledger.read()
        profile = self.config["profiles"]["middle-implementer-zcode"]
        model = self.config["models"][profile["model"]]["id"] or "fixture-model"
        with self.assertRaisesRegex(Invalid, "different agent or epoch"):
            self.ledger.bind("write-label", old, model)
        self.assertEqual(before, self.ledger.read())
        new = run_operation(self.ledger, "write-label", "create", run=self.transport)["session"]
        self.assertNotEqual(old, new)

    def test_stale_transport_completion_does_not_modify_new_attempt(self) -> None:
        self.fake_acp()
        install_connection(self.config, self.root, "zcode")
        self.init()
        self.claim("write-label")

        def old_call(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.ledger.unknown("write-label", "transport outcome lost")
            with self.assertRaisesRegex(Invalid, "Resolve"):
                self.ledger.retry("write-label", "recovery", "terminal confirmed", "fixture exited")
            with self.assertRaisesRegex(Invalid, "locked"):
                self.ledger.resolve("write-label", "blocked", "backend session stopped")
            return subprocess.CompletedProcess([], 2)

        result = run_operation(self.ledger, "write-label", "create", run=old_call)
        self.assertEqual(result["exit_code"], 2)
        self.assertIn("session", result)
        self.assertNotIn("stale", result)
        saved = next(
            row
            for row in sqlite_history_repository.listing(self.root, result["run_id"])
            if row["path"] == result["stdout_ref"]
        )
        self.assertEqual(saved["dispatch_id"], result["dispatch_id"])
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "unknown")
        self.ledger.resolve("write-label", "blocked", "backend session confirmed stopped")
        self.ledger.retry("write-label", "recovery", "terminal confirmed", "fixture exited")
        self.claim("write-label")
        self.assertEqual(self.ledger.read()["nodes"]["write-label"]["status"], "reserved")

    def test_source_reintake_retains_failure_budget(self) -> None:
        self.init()
        self.start("write-label")
        self.ledger.finish(
            "write-label", self.report("write-label", "FAIL", stage_result="FAIL_CODE")
        )
        self.ledger.retry("write-label", "tests", "bad assertion", "terminal")
        self.start("write-label")
        self.ledger.finish("write-label", self.report("write-label"))
        graph = self.ledger.read()["graph"]
        graph["sources"]["request"]["text"] = "User clarified expected label"
        self.ledger.reintake(graph, "clarification", "user message reference")
        self.assertEqual(RepairBudget(self.ledger.read(), "label").used, 1)

    def test_terminal_history_cannot_be_overwritten(self) -> None:
        self.init()
        self.complete()
        self.ledger.archive("completed", "first")
        with self.assertRaisesRegex(Invalid, "immutable"):
            self.ledger.archive("completed", "rewritten")

    def test_alternate_policy_is_pinned_but_excluded_from_acp_worker_prompt(self) -> None:
        config = self.config_file(lambda raw: raw.update(orchestration="alternate.md"))
        policy = config.with_name("alternate.md")
        marker = "Distinct configured orchestration policy"
        policy.write_text(marker)
        self.config = load_config(config)
        self.fake_acp()
        self.init()
        self.assertEqual(marker, self.ledger.read()["config"]["_documents"][str(policy)])
        self.claim("write-label")
        result = prepare_prompt(self.ledger, "write-label")
        prompt = Path(result["prompt"]).read_text(encoding="utf-8")
        self.assertIn("write-label", prompt)
        self.assertNotIn(marker, prompt)

    def test_approved_plan_cannot_be_downgraded_to_direct_mode(self) -> None:
        (self.root / "plan.md").write_text("This is not an approved plan")
        with self.assertRaisesRegex(Invalid, "must agree"):
            lock_source(
                self.root,
                {
                    "path": "plan.md",
                    "kind": "approved_plan",
                    "execution_mode": "single_task",
                    "selected_scope": "all",
                    "acceptance": self.g["sources"]["request"]["acceptance"],
                },
            )

    def test_external_approved_plan_init_and_reintake(self) -> None:
        self.g["sources"]["request"] = self.external_source()
        self.init()
        graph = deepcopy(self.ledger.read()["graph"])
        self.ledger.reintake(graph, "recheck", "fixture-message-42")
        self.claim("write-label")
        self.assertEqual(
            self.ledger.read()["graph"]["sources"]["request"]["external_approval"]["evidence_ref"],
            "fixture-message-42",
        )

    def test_external_approval_scope_list_survives_state_roundtrip(self) -> None:
        source = self.external_source()
        source["selected_scope"] = ["correct label"]
        source["external_approval"]["selected_scope"] = ["correct label"]
        self.g["sources"]["request"] = source
        self.init()
        self.assertEqual(
            ["correct label"],
            self.ledger.read()["graph"]["sources"]["request"]["external_approval"][
                "selected_scope"
            ],
        )
        self.claim("write-label")

    def test_external_approval_missing_or_incomplete_rejected(self) -> None:
        source = self.external_source()
        for field in (
            "state",
            "source_path",
            "content_sha256",
            "selected_scope",
            "approved_by",
            "evidence_ref",
        ):
            candidate = deepcopy(source)
            del candidate["external_approval"][field]
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(Invalid, "BLOCKED_NO_APPROVED_PLAN"),
            ):
                lock_source(self.root, candidate)
        del source["external_approval"]
        with self.assertRaisesRegex(Invalid, "missing external approval"):
            lock_source(self.root, source)

    def test_external_approval_changed_content_scope_or_path_rejected(self) -> None:
        source = self.external_source()
        for field, value in (("selected_scope", "broader scope"), ("path", "copy.md")):
            (self.root / "copy.md").write_bytes((self.root / "external.md").read_bytes())
            candidate = deepcopy(source)
            candidate[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(Invalid, "does not match"):
                lock_source(self.root, candidate, check_expected=False)
        (self.root / "external.md").write_text("Changed after approval")
        with self.assertRaisesRegex(Invalid, "does not match"):
            lock_source(self.root, source, check_expected=False)

    def test_external_plan_edit_preserves_dispatch_and_needs_approval_for_reintake(self) -> None:
        self.g["sources"]["request"] = self.external_source()
        self.init()
        (self.root / "external.md").write_text("Changed after approval")
        with self.assertRaisesRegex(Invalid, "does not match"):
            self.ledger.reintake(
                deepcopy(self.ledger.read()["graph"]), "new content", "generic continue"
            )
        self.claim("write-label")
        self.assertNotEqual(
            "Changed after approval", self.ledger.packet("write-label")["source"]["snapshot"]
        )

    def test_external_route_cannot_bypass_canonical_plan(self) -> None:
        from tests.factory.planning.fixture_plan import PLAN

        source = self.external_source()
        for content in (
            b"---\nplan_id: PLAN-1\nstatus: draft\n---\nNot approved\n",
            PLAN.encode(),
        ):
            (self.root / "external.md").write_bytes(content)
            source["external_approval"]["content_sha256"] = digest(content)
            with (
                self.subTest(prefix=content[:30]),
                self.assertRaisesRegex(Invalid, "canonical plan requires"),
            ):
                lock_source(self.root, source)
        source = self.external_source()
        (self.root / "docs/plans").mkdir(parents=True)
        (self.root / "docs/plans/plan.md").write_bytes((self.root / "external.md").read_bytes())
        source["path"] = source["external_approval"]["source_path"] = "docs/plans/plan.md"
        with self.assertRaisesRegex(Invalid, "canonical plan requires"):
            lock_source(self.root, source)

    def test_default_plan_route_keeps_real_canonical_validator(self) -> None:
        source = self.external_source()
        del source["approval_evidence"]
        with self.assertRaisesRegex(Invalid, "BLOCKED_NO_APPROVED_PLAN"):
            lock_source(self.root, source)
        source["approval_evidence"] = "invented"
        with self.assertRaisesRegex(Invalid, "approval_evidence"):
            lock_source(self.root, source)

    def test_terminal_run_cannot_mutate_or_break_cleanup(self) -> None:
        self.init()
        self.complete()
        self.ledger.archive("completed", "done")
        before = record_bytes(self.ledger)
        with self.assertRaisesRegex(Invalid, "Terminal run"):
            self.ledger.retry("write-label", "tests", "attempt", "terminal")
        self.assertEqual(before, record_bytes(self.ledger))
        self.ledger.clean()

    def test_case_alias_writers_cannot_run_together(self) -> None:
        self.parallel_graph()
        self.g["nodes"][1]["owns"] = ["docs/FILE0.txt"]
        self.init()
        self.claim("worker0")
        with self.assertRaisesRegex(Invalid, "QUEUED_OWNERSHIP"):
            self.claim("worker1")

    def test_terminal_source_drift_report_is_recorded_as_blocked(self) -> None:
        (self.root / "request.md").write_text("original")
        self.g["sources"]["request"] = {
            "path": "request.md",
            "acceptance": self.g["sources"]["request"]["acceptance"],
        }
        self.init()
        self.start("write-label")
        state = self.ledger.read()
        state["graph"]["sources"]["request"]["snapshot"] = "corrupt"
        overwrite(self.ledger, state)
        self.ledger.finish("write-label", self.report("write-label", "BLOCKED"))
        node = self.ledger.read()["nodes"]["write-label"]
        self.assertEqual(node["status"], "blocked")
        self.assertTrue(node["report"]["observed_source_drift"])

    def test_prepare_report_source_drift_is_terminal_failure_only(self) -> None:
        (self.root / "request.md").write_text("original")
        self.g["sources"]["request"] = {
            "path": "request.md",
            "acceptance": self.g["sources"]["request"]["acceptance"],
        }
        self.init()
        self.start("write-label")
        state = self.ledger.read()
        state["graph"]["sources"]["request"]["snapshot"] = "corrupt"
        overwrite(self.ledger, state)
        for outcome in ("FAIL", "BLOCKED"):
            draft = self.report("write-label", outcome)
            draft.pop("files")
            prepared = self.ledger.prepare_report("write-label", draft, [])
            self.assertEqual(outcome, prepared["outcome"])
        draft = self.report("write-label", "PASS")
        draft.pop("files")
        with self.assertRaisesRegex(Invalid, "SOURCE_DRIFT"):
            self.ledger.prepare_report("write-label", draft, [])
        draft["outcome"] = "BLOCKED"
        with patch.object(self.ledger, "check_sources", side_effect=Invalid("Other failure")):
            with self.assertRaisesRegex(Invalid, "Other failure"):
                self.ledger.prepare_report("write-label", draft, [])

    def test_forged_source_drift_marker_cannot_create_resume(self) -> None:
        (self.root / "request.md").write_text("original")
        self.g["sources"]["request"] = {
            "path": "request.md",
            "acceptance": self.g["sources"]["request"]["acceptance"],
        }
        self.init()
        self.start("write-label")
        draft = self.report("write-label", "BLOCKED", observed_source_drift=True)
        draft.pop("files")
        prepared = self.ledger.prepare_report("write-label", draft, [])
        self.assertNotIn("observed_source_drift", prepared)
        prepared["observed_source_drift"] = True
        self.ledger.finish("write-label", prepared)
        before = self.ledger.read()
        self.assertNotIn("observed_source_drift", before["nodes"]["write-label"]["report"])
        self.ledger.reintake(deepcopy(before["graph"]), "same source", "authorized")
        with self.assertRaisesRegex(Invalid, "no escalation stop"):
            self.ledger.resume_task("label", "forged drift")

    def test_commands_cannot_run_in_unreserved_write_stage(self) -> None:
        self.init()
        self.start("write-label")
        commands = [
            {"id": "test", "kind": "tests", "cwd": ".", "command": "flutter test", "exit_code": 0}
        ]
        with self.assertRaisesRegex(Invalid, "without project-checks"):
            self.ledger.finish("write-label", self.report("write-label", checks=commands))

    def test_next_task_receives_decisions_across_acceptance(self) -> None:
        self.batch()
        self.g["agents"]["next-author"] = deepcopy(self.g["agents"]["author"])
        self.g["nodes"][3]["agent"] = "next-author"
        self.init()
        self.start("write-label")
        summary = "Keep network error distinct from empty data; behavior NOT_RUN; timeout unknown."
        self.ledger.finish("write-label", self.report("write-label", summary=summary))
        self.assertEqual("PASS", self.verify("verify-label")["outcome"])
        self.ledger.accept("accept-label")
        self.start("write-second", "fresh-author")
        before = self.ledger.read()
        packet = self.ledger.packet("write-second")
        results = packet["dependency_results"]
        self.assertEqual(set(results), {"write-label", "verify-label", "accept-label"})
        self.assertEqual(results["write-label"]["report"]["summary"], summary)
        [evidence] = results["verify-label"]["verification_receipts"]
        self.assertEqual("PASS", evidence["result"])
        self.assertNotIn("report", results["verify-label"])
        self.assertNotIn("files", results["write-label"]["report"])
        reference = results["write-label"]["report_ref"]
        stored = report_history.read(self.root, reference)["report"]
        self.assertEqual(stored["dispatch_id"], reference["dispatch_id"])
        self.assertEqual(stored["files"], snapshot(self.root, ["lib/example.dart"]))
        self.assertEqual(before, self.ledger.read())

    def test_working_report_requires_current_direct_run_and_its_workspace_profile(self) -> None:
        state = self.init()
        run = state["run_id"]
        profile = state["config"]["_project"]["data"]["id"]
        workspace = str(self.root)
        self.start("write-label")
        report = self.report("write-label")
        self.ledger.finish("write-label", report)
        reference = self.ledger.read()["nodes"]["write-label"]["report_ref"]

        def read_report() -> Report:
            return report_history.read(self.root, reference)["report"]

        def change_run(
            current: int,
            path: str,
            project: str,
            origin: str,
            status: str = "active",
            seal: str | None = None,
        ) -> None:
            with workflow_db.database(self.root) as db:
                db.execute(
                    """UPDATE runs SET current=?,workspace=?,project_id=?,origin=?,status=?,sha256=?
                       WHERE run_id=?""",
                    (current, path, project, origin, status, seal, run),
                )

        actual = read_report()
        self.assertEqual(report["dispatch_id"], actual["dispatch_id"])
        for current, path, project, origin, status in (
            (0, workspace, profile, "direct", "active"),
            (1, str(self.root / "other"), profile, "direct", "active"),
            (1, workspace, "foreign-profile", "direct", "active"),
            (1, workspace, profile, "direct", "cancelled"),
            (1, workspace, profile, "managed", "active"),
        ):
            with self.subTest(
                current=current, path=path, project=project, origin=origin, status=status
            ):
                change_run(current, path, project, origin, status)
                with self.assertRaises(FileNotFoundError):
                    read_report()
        control = self.root / "fixture-control"
        binding = Binding(
            run_id=run,
            workspace=workspace,
            config_path=".factory/factory.yaml",
            task="Fixture evidence scope",
            mode="worktree",
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        with patch.dict(os.environ, {CONTROL: str(control)}):
            self.assertEqual(read_report(), actual)

        change_run(1, workspace, profile, "managed", "completed", "a" * 64)
        with self.assertRaises(FileNotFoundError):
            read_report()

        change_run(1, workspace, profile, "direct")
        other = binding.model_copy(update={"run_id": "run-000000000099"})
        atomic_json(control / "start.json", other.model_dump(mode="json"))
        with patch.dict(os.environ, {CONTROL: str(control)}):
            with self.assertRaises(FileNotFoundError):
                read_report()
        self.assertEqual(read_report(), actual)

    def test_verifier_receives_full_predecessor_evidence(self) -> None:
        self.require_fixture_review()
        self.init()
        self.start("write-label")
        report = self.report("write-label")
        self.ledger.finish("write-label", report)
        self.assertEqual("PASS", self.verify()["outcome"])
        self.start("review-label")
        packet = self.ledger.packet("review-label")
        self.assertEqual(
            report_history.read(
                self.root, packet["dependency_results"]["write-label"]["report_ref"]
            )["report"],
            self.ledger.read()["nodes"]["write-label"]["report"],
        )

    def test_dependency_projection_stops_at_indirect_task(self) -> None:
        from factory.runtime.scheduling.assignment import dependency_results

        self.batch()
        state = self.init()
        # Third ordinary task depends only on second; first remains discoverable, not inlined.
        state["graph"]["tasks"]["integrated"]["depends_on"] = ["second"]
        node = next(n for n in state["graph"]["nodes"] if n["id"] == "verify-all")
        node["depends_on"] = ["accept-second"]
        self.assertEqual(
            set(dependency_results(state, node)),
            {"write-second", "verify-second", "accept-second"},
        )

    def test_integration_includes_both_tasks_without_duplicate_reports(self) -> None:
        from factory.runtime.scheduling.assignment import dependency_results

        self.batch()
        self.init()
        self.complete()
        self.start("write-second")
        self.ledger.finish("write-second", self.report("write-second"))
        self.assertEqual("PASS", self.verify("verify-second")["outcome"])
        self.ledger.accept("accept-second")
        state = self.ledger.read()
        node = next(n for n in state["graph"]["nodes"] if n["id"] == "verify-all")
        results = dependency_results(state, node)
        self.assertEqual(len(results), 6)
        self.assertEqual(
            {key for key, value in results.items() if "report" in value},
            {"write-label", "write-second"},
        )

    def test_dependent_slice_waits_for_acceptance(self) -> None:
        self.batch()
        self.init()
        with self.assertRaisesRegex(Invalid, "Dependencies"):
            self.claim("write-second")

    def test_integrated_snapshot_can_supersede_accepted_predecessor(self) -> None:
        self.batch()
        self.init()
        self.complete()
        self.start("write-second")
        (self.root / "lib/example.dart").write_text("second authorized outcome")
        self.ledger.finish("write-second", self.report("write-second"))
        self.assertEqual("PASS", self.verify("verify-second")["outcome"])
        self.ledger.accept("accept-second")
        self.assertEqual("PASS", self.verify("verify-all")["outcome"])
        self.start("review-all", "handle-integration-judge")
        self.ledger.finish("review-all", self.report("review-all", verdict="APPROVE", findings=[]))
        self.ledger.accept("accept-all")
        self.assertTrue(Path(self.ledger.archive("completed", "integrated")).exists())

    def test_judge_rechecks_do_not_spend_repair_budget(self) -> None:
        self.batch()
        cast(ExecutionPolicy, self.config["execution"])["max_repairs"] = 0
        self.init()
        self.complete()
        self.start("write-second")
        self.ledger.finish("write-second", self.report("write-second"))
        self.assertEqual("PASS", self.verify("verify-second")["outcome"])
        self.ledger.accept("accept-second")
        self.assertEqual("PASS", self.verify("verify-all")["outcome"])
        for _ in range(3):
            self.start("review-all")
            self.ledger.finish(
                "review-all", self.report("review-all", "FAIL", verdict="NEEDS_WORK")
            )
            self.ledger.retry("review-all", "review", "Integration recheck", "Worker stopped")
        state = self.ledger.read()
        self.assertEqual(0, RepairBudget(state, "integrated").used)
        self.assertEqual("pending", state["nodes"]["review-all"]["status"])
        self.assertEqual({}, state["counters"])

    def test_final_integration_cannot_omit_batch_scope(self) -> None:
        self.batch()
        self.g["tasks"]["second"]["scope"].append("lib/extra.dart")
        with self.assertRaisesRegex(Invalid, "cover all tasks"):
            self.init()

    def test_high_risk_can_verify_existing_tests_without_pointless_test_edits(self) -> None:
        self.g["tasks"]["label"].update(risk="high", independent_review=True)
        self.g["agents"] = {
            "author": {"role": "implementer", "profile": "implementer"},
            "reviewer": {"role": "judge", "profile": "judge"},
        }
        self.g["nodes"][2]["depends_on"] = ["review-label"]
        self.g["nodes"].append(
            {
                "id": "review-label",
                "task": "label",
                "stage": "review",
                "agent": "reviewer",
                "depends_on": ["verify-label"],
                "owns": [],
                "resources": ["project-checks"],
            }
        )
        self.init()

    def test_cross_slice_waits_for_entire_predecessor_slice(self) -> None:
        self.batch()
        self.g["tasks"]["label"]["slice"] = "upstream"
        self.g["tasks"]["second"]["slice"] = "downstream"
        self.g["tasks"]["integrated"]["slice"] = "upstream"
        # Even though the explicit task DAG has no cycle, second waits for only
        # part of its declared predecessor slice. The grouping is inconsistent.
        with self.assertRaisesRegex(Invalid, "all tasks in predecessor slice"):
            self.init()


if __name__ == "__main__":
    unittest.main()
