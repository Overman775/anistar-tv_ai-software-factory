"""Check receipt and relay behavior after a lost remote command response."""

import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import chdir, closing
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_path
from factory.isolated_runs import receiver
from factory.isolated_runs.binding import Binding, Lease, read_binding
from factory.runtime.workflow_core import atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class RemotePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup)
        self.root = self.fixture.root
        self.control = self.root / "control"
        self.bin = self.root / "bin"
        self.executable(self.bin / "codex")

    def executable(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 19\n", encoding="utf-8")
        path.chmod(0o755)

    def config(self, model: str = "sol") -> Path:
        def configure(data: dict[str, Any]) -> None:
            data["orchestrator"] = {"model": "sol"}
            data["models"]["fixture-claude"] = {"id": "fixture-claude", "adapter": "claude"}
            data["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = model
            data["acpx"]["command"] = CLIENT_COMMAND

        config = self.fixture.config_file(configure)
        binding = Binding(
            run_id=RemoteReceiverTests.RUN,
            workspace=str(self.root),
            config_path=config.relative_to(self.root).as_posix(),
            mode="container",
            task="fixture readiness",
            resource_id=RemoteReceiverTests.RESOURCE,
        )
        atomic_json(self.control / "start.json", binding.model_dump())
        return config

    def preflight(self) -> Mock:
        with (
            chdir(self.root),
            patch.dict(os.environ, {"PATH": os.pathsep.join((str(self.bin), "tools"))}, clear=True),
            patch.object(
                receiver, "_remote_environment", return_value={"OPENAI_API_KEY": "fixture"}
            ),
            patch(
                "factory.isolated_runs.receiver.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
        ):
            receiver.remote_preflight(self.control)
        return run

    def assert_only_login_probes(self, run: Mock) -> None:
        self.assertEqual(
            [item.args[0] for item in run.call_args_list],
            [
                ["codex", "-c", 'cli_auth_credentials_store="file"', "login", "--with-api-key"],
                ["codex", "login", "status"],
            ],
        )

    def test_remote_preflight_requires_selected_native_worker_executable(self) -> None:
        self.config("fixture-claude")
        with self.assertRaisesRegex(ValueError, "Missing native worker executable: claude"):
            self.preflight()
        self.executable(self.bin / "claude")
        self.assert_only_login_probes(self.preflight())

    def test_review_checker_prepares_development_runtime_before_coordinator(self) -> None:
        self.fixture.fixture_policy = """\
id: fixture-readiness
gates:
  - id: review-checker
    at: [code-review.complete]
    checks:
      - id: full-checker
        level: slice
        kind: static
        method: full checker
        execution: {argv: [.factory/tooling/bin/cli, tooling, check, --json], cwd: ., timeout_seconds: 10}
"""
        self.config()
        run = self.preflight()
        self.assertIn(
            [".factory/tooling/bin/cli", "setup", "--dev"],
            [call.args[0] for call in run.call_args_list],
        )
        setup = next(
            call
            for call in run.call_args_list
            if call.args[0] == [".factory/tooling/bin/cli", "setup", "--dev"]
        )
        self.assertEqual(
            setup.kwargs["env"]["FACTORY_SETUP_PYTHON"],
            str(
                self.root.resolve()
                / ".factory/.venv"
                / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            ),
        )
        marker = self.root / ".factory/.venv/.factory-ready.json"
        atomic_json(marker, {"development": True})
        self.assert_only_login_probes(self.preflight())

    def test_remote_preflight_resolves_project_test_commands_in_each_stage_cwd(self) -> None:
        self.fixture.fixture_policy = """\
id: fixture-readiness
gates:
  - id: fixture-tests
    at: [implement.verify]
    checks:
      - id: composite-suite
        level: final
        kind: tests
        method: exercise the composite fixture
        execution: {argv: [], cwd: ., timeout_seconds: 10, stages: [prepare-suite, unit-suite]}
      - id: prepare-suite
        level: final
        kind: static
        method: prepare the fixture
        execution: {argv: [prepare-suite], cwd: suite, timeout_seconds: 10}
      - id: unit-suite
        level: final
        kind: tests
        method: run the fixture test
        execution: {argv: [./test-suite], cwd: suite, timeout_seconds: 10}
  - id: special-review
    at: [code-review.complete]
    checks:
      - id: unrelated-review-tool
        level: slice
        kind: tests
        method: run only in a different process
        execution: {argv: [not-required-for-implement], cwd: ., timeout_seconds: 10}
"""
        self.config()
        self.executable(self.root / "test-suite")
        self.executable(self.root / "suite" / "test-suite")
        with self.assertRaisesRegex(
            ValueError, "Project test executable unavailable.*prepare-suite"
        ):
            self.preflight()
        self.executable(self.root / "suite" / "tools" / "prepare-suite")
        (self.root / "suite" / "test-suite").unlink()
        with self.assertRaisesRegex(ValueError, "Project test executable unavailable.*unit-suite"):
            self.preflight()
        self.executable(self.root / "suite" / "test-suite")
        self.assert_only_login_probes(self.preflight())

    def test_remote_preflight_uses_installed_acpx_runner_for_selected_profile(self) -> None:
        config = self.config("glm-5-3")
        self.executable(self.bin / "zcode-acp")
        with self.assertRaisesRegex(ValueError, "ACPX is not installed"):
            self.preflight()
        self.executable(client_path(config.parent / CLIENT_DIRECTORY))
        self.assert_only_login_probes(self.preflight())


class RemoteReceiverTests(unittest.TestCase):
    RUN = "run-0123456789ab"
    RESOURCE = "sandbox-test-resource"
    ATTEMPT = "1" * 32

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binding = Binding(
            run_id=self.RUN,
            workspace=str(self.directory),
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id=self.RESOURCE,
        )
        atomic_json(self.directory / "start.json", binding.model_dump())
        atomic_json(self.directory / "model-env.json", {"OPENAI_API_KEY": "fixture-model-key"})

    def test_disconnect_after_spawn_reuses_attempt_and_same_receipt(self) -> None:
        with patch("factory.isolated_runs.receiver.subprocess.Popen") as spawn:
            self.assertIsNone(receiver.remote_start(self.directory, self.RESOURCE, self.ATTEMPT))
            self.assertIsNone(receiver.remote_start(self.directory, self.RESOURCE, self.ATTEMPT))
            spawn.assert_called_once()
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertTrue(all("fixture-model-key" not in arg for arg in spawn.call_args.args[0]))
        child = Mock(pid=os.getpid(), stdin=StringIO(), stdout=StringIO())
        child.wait.return_value = 0

        def launching(*args: object, **kwargs: object) -> Mock:
            observation = receiver.observe(self.directory)
            self.assertEqual(observation.process, "alive")
            self.assertEqual(observation.coordinator_process, "unstarted")
            self.assertIsNone(observation.start_receipt)
            return child

        with (
            patch.object(receiver, "_prompt", return_value="fixture"),
            patch.object(receiver, "coordinator_command", return_value=("fixture", "medium")),
            patch.object(receiver, "_started", return_value="fixture-process-birth"),
            patch("factory.isolated_runs.receiver.subprocess.Popen", side_effect=launching) as turn,
            patch.object(receiver, "_journal", return_value=None),
        ):
            receiver.start(self.directory, remote=True)
            receiver.start(self.directory, remote=True)
            turn.assert_called_once()
            observation = receiver.observe(self.directory)
        receipt = receiver.StartReceipt(
            run_id=self.RUN, resource_id=self.RESOURCE, start_attempt_id=self.ATTEMPT
        )
        self.assertEqual(
            receiver.remote_start(self.directory, self.RESOURCE, self.ATTEMPT), receipt
        )
        self.assertEqual(observation.start_receipt, receipt)
        process = receiver._process(self.directory, "receiver")
        assert process is not None
        self.assertEqual(process.pid, os.getpid())
        self.assertFalse((self.directory / "model-env.json").exists())
        with self.assertRaisesRegex(ValueError, "start attempt changed"):
            receiver.remote_start(self.directory, self.RESOURCE, "2" * 32)

    def test_worker_grant_checks_receipt_request_and_stop_under_lock(self) -> None:
        binding = read_binding(self.directory).model_copy(update={"start_attempt_id": self.ATTEMPT})
        atomic_json(self.directory / "start.json", binding.model_dump())
        receipt = receiver.StartReceipt(
            run_id=self.RUN, resource_id=self.RESOURCE, start_attempt_id=self.ATTEMPT
        )
        atomic_json(self.directory / "start-receipt.json", receipt.model_dump())
        lease = Lease(run_id=self.RUN, dispatch="2" * 32, pool="test")
        request = self.directory / "leases" / f"{lease.dispatch}.request"
        atomic_json(request, lease.model_dump())
        checksum = digest(lease.model_dump_json().encode())
        grant = request.with_suffix(".granted")
        with self.assertRaisesRegex(ValueError, "current start receipt"):
            receiver.remote_grant(self.directory, self.RESOURCE, "3" * 32, lease.dispatch, checksum)
        with self.assertRaisesRegex(ValueError, "request changed"):
            receiver.remote_grant(
                self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, "bad-checksum"
            )
        self.assertFalse(grant.exists())
        receiver.remote_grant(self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum)
        stat = grant.stat()
        receiver.remote_grant(self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum)
        self.assertEqual(grant.stat().st_mtime_ns, stat.st_mtime_ns)
        atomic_json(self.directory / "stop.json", {"reason": "fixture stop"})
        with self.assertRaisesRegex(ValueError, "Stop was recorded"):
            receiver.remote_grant(
                self.directory, self.RESOURCE, self.ATTEMPT, lease.dispatch, checksum
            )

    def test_backup_includes_committed_wal_without_modifying_the_active_database(self) -> None:
        database = self.directory / "active.sqlite3"
        archive = self.directory / "journal.sqlite3"
        stale = archive.with_suffix(".pending")
        stale.write_bytes(b"interrupted previous backup")
        with closing(sqlite3.connect(database)) as active:
            active.execute("CREATE TABLE messages (entry TEXT)")
            active.execute("INSERT INTO messages VALUES ('initial')")
            active.commit()
            self.assertEqual(active.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            active.execute("INSERT INTO messages VALUES ('committed in WAL')")
            active.commit()
            wal = Path(f"{database}-wal")
            before = (database.read_bytes(), wal.read_bytes())

            with closing(sqlite3.connect(database.as_uri() + "?immutable=1", uri=True)) as base:
                self.assertEqual(
                    base.execute("SELECT entry FROM messages").fetchall(), [("initial",)]
                )
            receiver._backup(database, archive)

            self.assertEqual((database.read_bytes(), wal.read_bytes()), before)
            self.assertEqual(active.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            active.execute("INSERT INTO messages VALUES ('after backup')")
            active.commit()
        self.assertEqual(list(self.directory.glob("journal.sqlite3*")), [archive])
        self.assertEqual(stale.read_bytes(), b"interrupted previous backup")
        with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as saved:
            self.assertEqual(saved.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(
                saved.execute("SELECT entry FROM messages").fetchall(),
                [("initial",), ("committed in WAL",)],
            )

    def test_backup_rejects_a_neighboring_sidecar_and_preserves_an_existing_output(self) -> None:
        database = self.directory / "active.sqlite3"
        archive = self.directory / "journal.sqlite3"
        with closing(sqlite3.connect(database)) as active:
            active.execute("CREATE TABLE messages (entry TEXT)")
        archive.write_bytes(b"existing archive")
        sidecar = Path(f"{archive}-wal")
        sidecar.write_bytes(b"unexpected sidecar")
        with self.assertRaisesRegex(ValueError, "neighboring journal file"):
            receiver._backup(database, archive)
        self.assertEqual(archive.read_bytes(), b"existing archive")
        self.assertEqual(sidecar.read_bytes(), b"unexpected sidecar")
