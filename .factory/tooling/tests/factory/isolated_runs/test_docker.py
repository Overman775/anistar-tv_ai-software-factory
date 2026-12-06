from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.isolated_runs.docker import (
    HARNESS_LABEL,
    OWNER_LABEL,
    RUN_LABEL,
    Container,
    DockerAdapter,
    DockerError,
    _Counters,
)
from factory.isolated_runs.observer import ObserverWorkspaceUnavailable

_ID = "1" * 64
_IMAGE_ID = "sha256:" + "2" * 64


class DockerAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.adapter = DockerAdapter(Path(temporary.name))
        self.resource = Container("run-one", _ID, _IMAGE_ID, True, "running", None, False)

    def _inspect_data(self, *, owner: str, running: bool = True) -> str:
        return json.dumps(
            {
                "Id": _ID,
                "Image": _IMAGE_ID,
                "Config": {
                    "Labels": {
                        RUN_LABEL: self.resource.run_id,
                        OWNER_LABEL: owner,
                        HARNESS_LABEL: "true",
                    }
                },
                "State": {
                    "Status": "running" if running else "exited",
                    "Running": running,
                    "ExitCode": 0 if running else 137,
                    "OOMKilled": not running,
                },
                "HostConfig": {"Memory": 0},
            }
        )

    def test_stop_and_remove_reject_a_foreign_container(self) -> None:
        result = subprocess.CompletedProcess([], 0, self._inspect_data(owner="foreign"), "")
        with patch.object(self.adapter, "_docker", return_value=result) as cli:
            with self.assertRaisesRegex(DockerError, "ownership"):
                self.adapter.stop(self.resource)
            with self.assertRaisesRegex(DockerError, "ownership"):
                self.adapter.remove(self.resource)
        self.assertEqual(
            [entry.args[:2] for entry in cli.call_args_list],
            [
                ("container", "inspect"),
                ("container", "inspect"),
            ],
        )

    def test_daemon_unavailable_is_distinct_from_confirmed_absence(self) -> None:
        unavailable = subprocess.CompletedProcess([], 1, "", "Cannot connect to the Docker daemon")
        missing = subprocess.CompletedProcess([], 1, "", f"Error: No such container: {_ID}")
        with patch.object(self.adapter, "_docker", side_effect=[unavailable, missing]):
            with self.assertRaisesRegex(DockerError, "Cannot connect"):
                self.adapter.inspect(self.resource.run_id, self.resource.id)
            self.assertIsNone(self.adapter.inspect(self.resource.run_id, self.resource.id))

    def test_exited_container_cannot_restart_or_run_commands(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, self._inspect_data(owner=self.adapter.owner, running=False), ""
        )
        with patch.object(self.adapter, "_docker", return_value=result) as cli:
            with self.assertRaisesRegex(DockerError, "requires a created container"):
                self.adapter.start(self.resource)
            with self.assertRaisesRegex(DockerError, "exited"):
                self.adapter.call(self.resource, ("true",), detach=True)
            observed = self.adapter.stop(self.resource)
        self.assertEqual(observed.exit_code, 137)
        self.assertTrue(observed.oom_killed)
        self.assertTrue(
            all(entry.args[:2] == ("container", "inspect") for entry in cli.call_args_list)
        )

    def test_observer_never_initializes_an_absent_workspace(self) -> None:
        missing = self.adapter.root / "missing-workspace"

        def docker(*argv: str, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ("container", "inspect"):
                return subprocess.CompletedProcess(
                    argv, 0, self._inspect_data(owner=self.adapter.owner), ""
                )
            self.assertEqual(argv[:6], ("container", "exec", "--workdir", "/", "--", _ID))
            self.assertEqual(
                argv[-3:], ("factory.isolated_runs.receiver", "observe", "/factory-run")
            )
            self.assertIn("-B", argv)
            return subprocess.run(
                argv[6:], cwd=self.adapter.root, capture_output=True, text=True, check=False
            )

        with (
            patch("factory.isolated_runs.docker.WORKSPACE", str(missing)),
            patch.object(self.adapter, "_docker", side_effect=docker) as command,
            patch.object(self.adapter, "_harness_call") as harness,
        ):
            for _ in range(2):
                with self.assertRaises(ObserverWorkspaceUnavailable):
                    self.adapter.observe(self.resource)
                self.assertFalse(missing.exists())
            harness.assert_not_called()
        self.assertEqual(
            [entry.args[:2] for entry in command.call_args_list],
            [("container", "inspect"), ("container", "exec")] * 2,
        )

    def test_docker_counters_report_workload_units_and_unlimited_memory(self) -> None:
        counters = _Counters.model_validate(
            {
                "memory_stats": {"usage": 6 * 1024**2, "stats": {"inactive_file": 2 * 1024**2}},
                "cpu_stats": {"cpu_usage": {"total_usage": 2_500_000_000}},
                "networks": {"eth0": {"rx_bytes": 800}, "eth1": {"rx_bytes": 25}},
            }
        )
        with (
            patch.object(self.adapter, "inspect", return_value=self.resource),
            patch.object(self.adapter, "_counters", return_value=counters),
        ):
            observed = self.adapter.sample(self.resource)
        self.assertEqual(observed["memory_mib"], 4)
        self.assertIsNone(observed["memory_limit_mib"])
        self.assertEqual(observed["cpu_seconds"], 2.5)
        self.assertEqual(observed["network_rx_bytes"], 825)

    def test_resumed_preparation_keeps_setup_origin_and_timing(self) -> None:
        with patch.object(self.adapter, "call", return_value="present\nsetup\n3.625\n") as command:
            actual = self.adapter._setup_environment(self.resource)
        self.assertEqual(actual, (False, 3.625))
        command.assert_called_once()

    def test_failed_setup_preserves_the_confirmed_checkout(self) -> None:
        recorded: list[dict[str, object]] = []
        with (
            patch.object(self.adapter, "_checkout"),
            patch.object(self.adapter, "call"),
            patch.object(
                self.adapter, "_setup_environment", side_effect=DockerError("setup failed")
            ),
            self.assertRaisesRegex(DockerError, "setup failed"),
        ):
            self.adapter.prepare(
                self.resource, "a" * 40, ".factory/factory.yaml", record=recorded.append
            )
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["last_preparation_stage"], "checkout")
        self.assertIn("checkout_ready_at", recorded[0])
        self.assertIn("checkout_seconds", recorded[0])

    def test_checkout_recovery_requires_the_original_run_branch_and_base(self) -> None:
        base = "a" * 40
        for branch in ("", "unrelated"):
            with (
                patch.object(self.adapter, "call", side_effect=[base, branch]),
                self.assertRaisesRegex(DockerError, "run-owned branch"),
            ):
                self.adapter._checkout(self.resource, base)
        with patch.object(
            self.adapter, "call", side_effect=[base, "worktree/factory-run-one\n"]
        ) as command:
            self.adapter._checkout(self.resource, base)
        self.assertEqual(command.call_count, 2)

    def test_codex_auth_binds_one_private_file_read_only_without_forwarding_variable(self) -> None:
        auth = self.adapter.root / "private-auth.json"
        auth.write_text("synthetic fixture", encoding="utf-8")
        auth.chmod(0o600)
        scratch = self.adapter.root / "scratch"
        scratch.mkdir()
        adapter = DockerAdapter(self.adapter.root, codex_auth_file_env="TEST_FACTORY_CODEX_AUTH")
        created = subprocess.CompletedProcess([], 0, _ID, "")
        with (
            patch.dict(os.environ, {"TEST_FACTORY_CODEX_AUTH": str(auth)}),
            patch.object(adapter, "find", return_value=()),
            patch.object(adapter, "_image_id", return_value=_IMAGE_ID),
            patch.object(adapter, "inspect", return_value=self.resource),
            patch.object(adapter, "_docker", return_value=created) as cli,
        ):
            adapter.create(self.resource.run_id, "project:fixture", scratch)
        args = cli.call_args.args
        self.assertIn(f"type=bind,source={auth},target=/root/.codex/auth.json,readonly", args)
        self.assertNotIn("TEST_FACTORY_CODEX_AUTH", args)
        self.assertNotIn("synthetic fixture", args)

    def test_codex_auth_rejects_unsafe_file_without_reporting_its_location(self) -> None:
        auth = self.adapter.root / "private-auth.json"
        auth.write_text("synthetic fixture", encoding="utf-8")
        auth.chmod(0o640)
        scratch = self.adapter.root / "scratch"
        scratch.mkdir()
        adapter = DockerAdapter(self.adapter.root, codex_auth_file_env="TEST_FACTORY_CODEX_AUTH")
        with (
            patch.dict(os.environ, {"TEST_FACTORY_CODEX_AUTH": str(auth)}),
            patch.object(adapter, "find", return_value=()),
            patch.object(adapter, "_docker") as cli,
        ):
            with self.assertRaisesRegex(DockerError, "private regular file") as error:
                adapter.create(self.resource.run_id, "project:fixture", scratch)
        self.assertNotIn(str(auth), str(error.exception))
        cli.assert_not_called()
