from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.install_source import OwnedFile
from factory.installation import write_receipt
from factory.isolated_runs.contracts import CollectReceipt
from factory.isolated_runs.docker import (
    HARNESS_LABEL,
    OWNER_LABEL,
    RUN_LABEL,
    RUNTIME,
    RUNTIME_PYTHON,
    SANDBOX_GROUPS,
    SANDBOX_ID_LABEL,
    SCRATCH,
    WORKSPACE,
    Container,
    DockerAdapter,
    DockerCreateRejected,
    DockerError,
    DockerExecInspection,
    DockerOwnershipError,
    DockerRuntime,
    _Counters,
)
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.observation_stream import (
    End,
    EndFrame,
    ObservationRequest,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
)
from factory.isolated_runs.observation_transport import (
    ObservationRetirementUnknown,
    ObservationSession,
    observation_session,
    pipe_receiver,
)
from factory.isolated_runs.observer import (
    SUPERVISED_CANCEL,
    SUPERVISED_FAILURE,
    ObserverWorkspaceUnavailable,
    supervised_observer,
)
from factory.isolated_runs.project import git
from factory.isolated_runs.receiver_records import ObservationView
from factory.isolated_runs.runtime_payload import RECEIVER_RUNTIME_MODULES, select_runtime_payload
from factory.locations import DirectoryIdentity, Installation, physical_checkout
from factory.paths import LOCAL_METHOD
from factory.runtime.workflow_core import Invalid, digest

_ID = "1" * 64
_IMAGE_ID = "sha256:" + "2" * 64


@pytest.mark.level("integration")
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

    def test_opensandbox_matches_one_exact_container_and_read_only_exchange(self) -> None:
        sandbox_id = "aabbccdd-1122-3344-5566-aabbccddeeff"
        project = "3" * 32
        exchange = self.adapter.root / "exchange"
        args = (self.resource.run_id, sandbox_id, project, _IMAGE_ID, exchange)
        inspected = json.loads(self._inspect_data(owner=project))
        labels = inspected["Config"]["Labels"]
        labels.pop(HARNESS_LABEL)
        labels[SANDBOX_ID_LABEL] = sandbox_id
        inspected["Mounts"] = [
            {"Type": "bind", "Source": str(exchange), "Destination": SANDBOX_GROUPS, "RW": False}
        ]
        found = subprocess.CompletedProcess([], 0, _ID + "\n", "")
        record = subprocess.CompletedProcess([], 0, json.dumps(inspected), "")
        with patch.object(self.adapter, "_docker", side_effect=[found, record]) as cli:
            self.assertEqual(self.adapter.sandbox_container(*args).id, _ID)
        self.assertIn(f"label={SANDBOX_ID_LABEL}={sandbox_id}", cli.call_args_list[0].args)
        duplicate = subprocess.CompletedProcess([], 0, _ID + "\n" + "4" * 64 + "\n", "")
        with (
            patch.object(self.adapter, "_docker", return_value=duplicate),
            self.assertRaisesRegex(DockerError, "exactly one"),
        ):
            self.adapter.sandbox_container(*args)
        wrong_image = {**inspected, "Image": "sha256:" + "5" * 64}
        record = subprocess.CompletedProcess([], 0, json.dumps(wrong_image), "")
        with (
            patch.object(self.adapter, "_docker", side_effect=[found, record]),
            self.assertRaisesRegex(DockerError, "image identity"),
        ):
            self.adapter.sandbox_container(*args)
        for change in (
            {"Source": str(exchange / "other")},
            {"RW": True},
            {"Type": "volume"},
        ):
            changed = {**inspected, "Mounts": [{**inspected["Mounts"][0], **change}]}
            record = subprocess.CompletedProcess([], 0, json.dumps(changed), "")
            with (
                self.subTest(change=change),
                patch.object(self.adapter, "_docker", side_effect=[found, record]),
                self.assertRaisesRegex(DockerError, "mount differs"),
            ):
                self.adapter.sandbox_container(*args)

    def test_managed_missing_credentials_fail_before_recording_create_intent(self) -> None:
        scratch = self.adapter.root / "receiver"
        scratch.mkdir()
        checkpoint = Mock()
        with (
            patch.object(self.adapter, "find", return_value=()),
            patch.object(self.adapter, "_codex_auth_mount", return_value=None),
            patch.object(self.adapter, "_docker") as command,
            self.assertRaisesRegex(DockerError, "credentials are unavailable"),
        ):
            self.adapter.create(self.resource.run_id, "image", scratch, before_create=checkpoint)
        checkpoint.assert_not_called()
        command.assert_not_called()

    def test_managed_daemon_rejection_requires_an_empty_owned_resource_check(self) -> None:
        scratch = self.adapter.root / "receiver"
        scratch.mkdir()
        response = subprocess.CompletedProcess(
            [], 1, "", "Error response from daemon: invalid mount"
        )
        checkpoint = Mock()
        with (
            patch.object(self.adapter, "find", return_value=()) as find,
            patch.object(
                self.adapter, "_codex_auth_mount", return_value=self.adapter.root / "auth"
            ),
            patch.object(self.adapter, "_image_id", return_value=_IMAGE_ID),
            patch.object(self.adapter, "_docker", return_value=response),
            self.assertRaises(DockerCreateRejected),
        ):
            self.adapter.create(self.resource.run_id, "image", scratch, before_create=checkpoint)
        checkpoint.assert_called_once()
        self.assertEqual(find.call_count, 2)

    def test_managed_exec_uses_the_attested_container_directly(self) -> None:
        resource = replace(self.resource, managed=True)
        with (
            patch.object(self.adapter, "inspect", return_value=resource),
            patch.object(
                self.adapter, "_docker", return_value=subprocess.CompletedProcess([], 0, "ok", "")
            ) as cli,
            patch.object(self.adapter, "_harness_call") as harness,
        ):
            self.assertEqual(self.adapter.call(resource, ("true",)), "ok")
        cli.assert_called_once_with(
            "container", "exec", "--workdir", "/workspace", "--", _ID, "true"
        )
        harness.assert_not_called()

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


@pytest.fixture
def detached_docker(tmp_path: Path) -> DockerAdapter:
    root = tmp_path.resolve()
    source, workspace, home, scratch = (
        root / name for name in ("source", "copy", "factory-home", "output")
    )
    for folder in (source, workspace, home, scratch):
        folder.mkdir(mode=0o700)
    subprocess.run(["git", "init", "--quiet", "--template=", str(workspace)], check=True)
    owned = {}
    for name in (
        *(f"engine/factory/isolated_runs/{name}" for name in RECEIVER_RUNTIME_MODULES),
        "engine/requirements.txt",
        "engine/bootstrap.py",
        "factories/current/graphs/implement.yaml",
    ):
        entry = home / name
        entry.parent.mkdir(parents=True, exist_ok=True)
        data = name.encode()
        entry.write_bytes(data)
        entry.chmod(0o644)
        owned[name] = OwnedFile(name, 0o644, digest(data))
    (home / "state.sqlite3").write_text("not a runtime member", encoding="utf-8")
    st = home.stat()
    directory = DirectoryIdentity(path=str(home), device=st.st_dev, inode=st.st_ino)
    write_receipt(
        home,
        {
            "version": 1,
            "origin": {"kind": "fixture"},
            "source_sha256": "a" * 64,
            "home": str(home),
            "directory": directory.physical_key,
            "ready": True,
            "files": owned,
        },
    )
    installation = Installation(directory, home / "engine", home / LOCAL_METHOD, False)
    payload = select_runtime_payload(
        installation, graph_sha256="b" * 64, policy_sha256="c" * 64, integrations=()
    )
    return DockerAdapter(
        source,
        runtime=DockerRuntime(
            installation,
            payload,
            "d" * 32,
            physical_checkout(workspace),
            scratch,
            "e" * 32,
            _IMAGE_ID,
        ),
    )


@pytest.mark.level("integration")
@pytest.mark.parametrize("mask", [0o002, 0o022, 0o077])
def test_detached_docker_materialization_has_fixed_private_and_shared_modes(
    detached_docker: DockerAdapter, tmp_path: Path, mask: int
) -> None:
    root = detached_docker.root
    git(root, "init", "--quiet", "--template=", "-b", "main")
    owner_file = root / "src/value.txt"
    owner_file.parent.mkdir()
    owner_file.write_text("baseline\n", encoding="utf-8")
    git(root, "add", "--", "src/value.txt")
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "Synthetic baseline",
    )
    head = git(root, "rev-parse", "HEAD")
    original = {
        file: stat.S_IMODE(file.stat().st_mode)
        for file in (owner_file, owner_file.parent, root / ".git")
    }
    environment = Mock(spec=Environment)
    environment.root = root
    environment.directory = tmp_path.resolve() / "run" / "receiver"
    environment.run = Mock()
    environment.run.docker_approval = True
    environment.run.id = "run-aaaaaaaaaaaa"
    environment.run.base.commit = head
    staged = tmp_path.resolve() / "receiver.runtime"
    previous = os.umask(mask)
    try:
        checkout = Environment.detached_checkout(environment)
        detached_docker._stage_runtime(staged)
        assert os.umask(mask) == mask
    finally:
        os.umask(previous)

    assert stat.S_IMODE(checkout.stat().st_mode) == 0o700
    assert stat.S_IMODE((checkout / ".git").stat().st_mode) == 0o755
    assert stat.S_IMODE((checkout / "src").stat().st_mode) == 0o755
    assert stat.S_IMODE((checkout / "src/value.txt").stat().st_mode) == 0o644
    assert stat.S_IMODE(staged.stat().st_mode) == 0o700
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o755 for path, _, _ in (staged / "payload").walk()
    )
    assert (
        stat.S_IMODE((staged / "payload/engine/factory/isolated_runs/receiver.py").stat().st_mode)
        == 0o644
    )
    assert all(stat.S_IMODE(file.stat().st_mode) == mode for file, mode in original.items())
    assert git(root, "rev-parse", "HEAD") == head
    assert not git(root, "status", "--porcelain")


@pytest.mark.level("integration")
def test_installed_docker_mounts_only_its_run_paths(detached_docker: DockerAdapter) -> None:
    runtime = detached_docker.runtime
    assert runtime is not None
    run_home = (
        runtime.installation.projects / ("d" * 32) / "memory/isolated-runs" / "run-aaaaaaaaaaaa"
    )
    run_home.mkdir(mode=0o700, parents=True)
    workspace, scratch = run_home / "checkout", run_home / "receiver"
    runtime.workspace.root.directory.rename(workspace)
    scratch.mkdir(mode=0o700)
    approved = replace(
        runtime,
        workspace=physical_checkout(workspace),
        scratch=scratch,
        endpoint="unix:///test/rootless-docker.sock",
    )
    adapter = DockerAdapter(detached_docker.root, runtime=approved)
    assert adapter._runtime_paths(scratch) == (workspace, run_home / "receiver.runtime")
    with pytest.raises(DockerError, match="binds must name the selected run"):
        adapter._runtime_paths(scratch, run_id="run-bbbbbbbbbbbb")
    wrong = replace(approved, scratch=run_home)
    with pytest.raises(DockerError, match="binds must name the selected run"):
        DockerAdapter(detached_docker.root, runtime=wrong)._runtime_paths(run_home)


@pytest.mark.level("integration")
def test_detached_docker_does_not_create_with_stale_image(detached_docker: DockerAdapter) -> None:
    runtime = detached_docker.runtime
    assert runtime is not None
    with (
        patch.object(detached_docker, "find", return_value=()),
        patch.object(detached_docker, "_image_id", return_value="sha256:" + "c" * 64),
        patch.object(detached_docker, "_docker") as daemon,
        pytest.raises(DockerError, match="image identity differs"),
    ):
        detached_docker.create("run-aaaa", _IMAGE_ID, runtime.scratch)
    daemon.assert_not_called()
    assert not runtime.scratch.with_name("output.runtime").exists()


@pytest.mark.level("integration")
def test_detached_docker_stages_only_selected_bytes_and_reserves_physical_copy(
    detached_docker: DockerAdapter,
) -> None:
    adapter = detached_docker
    runtime = adapter.runtime
    assert runtime is not None
    staged = runtime.scratch.with_name("output.runtime") / "payload"
    workspace = runtime.workspace.root.directory
    resource = Container(
        "run-aaaa",
        _ID,
        _IMAGE_ID,
        False,
        "created",
        None,
        False,
        project_id=runtime.project_id,
        start_attempt_id=runtime.start_attempt_id,
        runtime_sha256=runtime.payload.sha256,
        workspace_key=runtime.workspace_key,
    )
    created = subprocess.CompletedProcess([], 0, _ID, "")
    conflict = subprocess.CompletedProcess([], 1, "", "Conflict. The name is already in use.")
    alias = workspace.with_name("copy-alias")
    alias.symlink_to(workspace, target_is_directory=True)
    second = DockerAdapter(
        adapter.root,
        runtime=replace(runtime, start_attempt_id="f" * 32, workspace=physical_checkout(alias)),
    )
    with (
        patch.object(adapter, "find", return_value=()),
        patch.object(adapter, "_image_id", return_value=_IMAGE_ID),
        patch.object(adapter, "_docker", return_value=created) as create,
        patch.object(adapter, "inspect", return_value=resource),
        patch.object(second, "find", return_value=()),
        patch.object(second, "_image_id", return_value=_IMAGE_ID),
        patch.object(second, "_docker", return_value=conflict) as second_create,
    ):
        assert (
            adapter.create("run-aaaa", _IMAGE_ID, runtime.scratch).runtime_sha256
            == runtime.payload.sha256
        )
        with pytest.raises(DockerError, match="already in use"):
            second.create("run-bbbb", _IMAGE_ID, runtime.scratch)
    first_args, second_args = create.call_args.args, second_create.call_args.args
    assert first_args[3] == second_args[3] == f"overfactory-copy-{runtime.workspace_key}"
    assert {
        first_args[index + 1] for index, argument in enumerate(first_args) if argument == "--mount"
    } == {
        f"type=bind,source={workspace},target={WORKSPACE}",
        f"type=bind,source={runtime.scratch},target={SCRATCH}",
        f"type=bind,source={staged},target={RUNTIME},readonly",
    }
    assert "--read-only" in first_args
    assert list(runtime.payload.verified_files(staged)) == list(
        runtime.payload.verified_files(runtime.installation.home.directory)
    )
    assert not (staged / "state.sqlite3").exists()

    with patch.object(adapter, "call", return_value="from package") as command:
        assert adapter.call_runtime(resource, "factory.cli", "help", "--json") == "from package"
        argv = command.call_args.args[1]
        assert argv[:3] == (RUNTIME_PYTHON, "-I", "-B")
        assert argv[5:] == (f"{RUNTIME}/engine", "factory.cli", "help", "--json")
        (staged / "engine/bootstrap.py").write_bytes(b"changed")
        with pytest.raises(Invalid, match="Changed detached runtime member"):
            adapter.call_runtime(resource, "factory.cli", "help", "--json")
    command.assert_called_once()


@pytest.mark.level("integration")
def test_detached_docker_refuses_unproven_mount_before_deletion(
    detached_docker: DockerAdapter,
) -> None:
    adapter = detached_docker
    runtime = adapter.runtime
    assert runtime is not None
    inspect = {
        "Id": _ID,
        "Image": _IMAGE_ID,
        "Config": {
            "Labels": {
                RUN_LABEL: "run-aaaa",
                OWNER_LABEL: adapter.owner,
                HARNESS_LABEL: "true",
                **runtime.labels(),
            }
        },
        "State": {"Status": "exited", "Running": False, "ExitCode": 0, "OOMKilled": False},
        "HostConfig": {"Memory": 0, "ReadonlyRootfs": True},
        "Mounts": [
            {"Type": "bind", "Source": str(runtime.scratch), "Destination": SCRATCH, "RW": True},
            {
                "Type": "bind",
                "Source": str(runtime.workspace.root.directory),
                "Destination": WORKSPACE,
                "RW": True,
            },
            {
                "Type": "bind",
                "Source": str(runtime.scratch.with_name("output.runtime") / "payload"),
                "Destination": RUNTIME,
                "RW": True,
            },
        ],
    }
    response = subprocess.CompletedProcess([], 0, json.dumps(inspect), "")
    with (
        patch.object(adapter, "_docker", return_value=response) as daemon,
        pytest.raises(DockerError, match="mount differs"),
    ):
        adapter.remove(Container("run-aaaa", _ID, _IMAGE_ID, False, "exited", 0, False))
    assert [invocation.args[:2] for invocation in daemon.call_args_list] == [
        ("container", "inspect")
    ]


@pytest.mark.level("integration")
def test_detached_prepare_requires_proof_from_selected_runtime(
    detached_docker: DockerAdapter,
) -> None:
    adapter = detached_docker
    runtime = adapter.runtime
    assert runtime is not None
    adapter._stage_runtime(runtime.scratch.with_name("output.runtime"))
    resource = Container(
        "run-aaaa",
        _ID,
        _IMAGE_ID,
        True,
        "running",
        None,
        False,
        runtime_sha256=runtime.payload.sha256,
    )
    base = "a" * 40
    profile = ("project-readiness",)
    recorded: list[dict[str, object]] = []
    head = f"{WORKSPACE}\n{WORKSPACE}/.git\n{base}\n"
    with (
        patch.object(adapter, "_require", return_value=resource),
        patch.object(adapter, "call", side_effect=["", head, "", "", '{"commands":[{}]}', ""]),
        patch.object(adapter, "_checkout") as checkout,
        patch.object(adapter, "_setup_environment") as setup,
    ):
        result = adapter.prepare(
            resource,
            base,
            "factory.yaml",
            scratch=runtime.scratch,
            profile_check=profile,
            record=recorded.append,
        )
    assert result["runtime_sha256"] == runtime.payload.sha256
    assert result["docker_image_id"] == _IMAGE_ID
    assert [event["last_preparation_stage"] for event in recorded] == [
        "checkout",
        "environment-check",
        "profile-check",
    ]
    checkout.assert_not_called()
    setup.assert_not_called()

    with (
        patch.object(adapter, "_require", return_value=resource),
        patch.object(adapter, "call", side_effect=["", head, "", "", ""]) as command,
        pytest.raises(DockerError, match="command catalog"),
    ):
        adapter.prepare(
            resource, base, "factory.yaml", scratch=runtime.scratch, profile_check=profile
        )
    assert command.call_count == 5
    assert all(request.args[1] != profile for request in command.call_args_list)


@pytest.mark.level("integration")
def test_detached_rejects_external_git_directory_before_create(
    detached_docker: DockerAdapter,
) -> None:
    runtime = detached_docker.runtime
    assert runtime is not None
    root = runtime.scratch.parent
    checkout = root / "separate-copy"
    metadata = root / "external-git"
    subprocess.run(
        [
            "git",
            "init",
            "--quiet",
            "--template=",
            "--separate-git-dir",
            str(metadata),
            str(checkout),
        ],
        check=True,
    )
    identity = physical_checkout(checkout)
    assert not identity.linked
    assert identity.git_dir.directory == metadata
    adapter = DockerAdapter(detached_docker.root, runtime=replace(runtime, workspace=identity))
    with (
        patch.object(adapter, "_docker") as daemon,
        pytest.raises(DockerError, match=r"internal \.git directory"),
    ):
        adapter.create("run-aaaa", _IMAGE_ID, runtime.scratch)
    daemon.assert_not_called()
    assert not runtime.scratch.with_name("output.runtime").exists()


@pytest.mark.level("integration")
def test_detached_stops_before_git_on_incompatible_bind_ownership(
    detached_docker: DockerAdapter,
) -> None:
    adapter = detached_docker
    runtime = adapter.runtime
    assert runtime is not None
    adapter._stage_runtime(runtime.scratch.with_name("output.runtime"))
    resource = Container(
        "run-aaaa",
        _ID,
        _IMAGE_ID,
        True,
        "running",
        None,
        False,
        runtime_sha256=runtime.payload.sha256,
    )
    with (
        patch.object(adapter, "_require", return_value=resource),
        patch.object(
            adapter,
            "call",
            side_effect=DockerError("Detached Docker bind ownership is incompatible"),
        ) as command,
        pytest.raises(DockerError, match="bind ownership"),
    ):
        adapter.prepare(resource, "a" * 40, "factory.yaml", scratch=runtime.scratch)
    command.assert_called_once()
    assert command.call_args.args[1][-3:] == (WORKSPACE, f"{WORKSPACE}/.git", SCRATCH)


@pytest.mark.level("integration")
def test_observation_docker_checks_the_foreground_identity_and_argv(
    detached_docker: DockerAdapter,
) -> None:
    runtime = detached_docker.runtime
    assert runtime is not None
    adapter = DockerAdapter(detached_docker.root)
    resource = Container("run-123456789abc", _ID, _IMAGE_ID, True, "running", None, False)
    extra = ("--follow", "synthetic")
    with patch.object(adapter, "_require", return_value=resource) as require:
        argv, _ = adapter.observation_argv(resource, extra, 3.0)
    require.assert_called_once_with(resource, running=True)
    assert argv[1:8] == ("container", "exec", "--interactive", "--workdir", WORKSPACE, "--", _ID)
    assert argv[8] == ".factory/.venv/bin/python" and argv[-4:] == ("observe", SCRATCH, *extra)
    assert "-t" not in argv and "--detach" not in argv

    installed = replace(resource, runtime_sha256=runtime.payload.sha256)
    with (
        patch.object(detached_docker, "_require", return_value=installed),
        patch.object(detached_docker, "_verify_runtime_for_execution") as verify,
    ):
        argv, _ = detached_docker.observation_argv(installed, extra, 3.0)
    verify.assert_called_once_with(installed)
    assert argv[8] == RUNTIME_PYTHON
    assert argv[-7:] == (
        "factory.isolated_runs.receiver",
        "--detached-runtime",
        runtime.payload.sha256,
        "observe",
        SCRATCH,
        *extra,
    )

    with (
        patch.object(adapter, "_require", side_effect=DockerOwnershipError("foreign resource")),
        pytest.raises(DockerOwnershipError),
    ):
        adapter.observation_argv(resource, extra, 3.0)
    with (
        patch.object(
            detached_docker, "_require", return_value=replace(installed, runtime_sha256="e" * 64)
        ),
        pytest.raises(DockerOwnershipError, match="approved runtime binding"),
    ):
        detached_docker.observation_argv(installed, extra, 3.0)


@pytest.mark.level("unit")
def test_docker_exec_inspection_requires_an_exact_single_reader_and_supervised_exit() -> None:
    inspection = DockerExecInspection("unix:///fixture/docker.sock", 1, 2)
    execution, other = "3" * 64, "4" * 64
    command = ("python", "-c", "supervisor", "a" * 32, "--follow", '{"next_fact":3}')
    status = {
        "ID": execution,
        "ContainerID": _ID,
        "Running": True,
        "ExitCode": None,
        "ProcessConfig": {"tty": False, "entrypoint": command[0], "arguments": command[1:]},
    }
    candidates = [execution, other]
    duplicate = False
    missing = False
    paths: list[str] = []

    async def engine(
        _transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        path = request.url.path
        assert request.method == "GET" and request.url.host == "localhost"
        paths.append(path)
        if path == f"/containers/{_ID}/json":
            return httpx.Response(200, json={"Id": _ID, "ExecIDs": candidates})
        if path == f"/exec/{execution}/json":
            return httpx.Response(404) if missing else httpx.Response(200, json=status)
        assert path == f"/exec/{other}/json"
        return httpx.Response(
            200,
            json={
                **status,
                "ID": other,
                "ProcessConfig": status["ProcessConfig"]
                if duplicate
                else {"tty": True, "entrypoint": "other", "arguments": []},
            },
        )

    async def check() -> None:
        nonlocal duplicate, missing
        found, command_sha256 = await inspection.identify(_ID, command)
        assert found == execution
        assert paths == [
            f"/containers/{_ID}/json",
            f"/exec/{execution}/json",
            f"/exec/{other}/json",
        ]
        duplicate = True
        with pytest.raises(DockerOwnershipError, match="ambiguous"):
            await inspection.identify(_ID, command)
        missing = True
        with pytest.raises(DockerError, match="status is unknown"):
            await inspection.confirm_exit(_ID, execution, command_sha256)
        missing = False
        paths.clear()
        status["Running"] = False
        for code in (0, SUPERVISED_FAILURE, SUPERVISED_CANCEL, 137, None):
            status["ExitCode"] = code
            assert await inspection.confirm_exit(_ID, execution, command_sha256) == (
                code in {0, SUPERVISED_FAILURE, SUPERVISED_CANCEL}
            )
        assert paths == [f"/exec/{execution}/json"] * 5
        status["ExitCode"] = 0
        status["ProcessConfig"] = {
            "tty": False,
            "entrypoint": command[0],
            "arguments": (*command[1:-1], '{"next_fact":4}'),
        }
        assert not await inspection.confirm_exit(_ID, execution, command_sha256)
        status["ContainerID"] = other
        with pytest.raises(DockerOwnershipError, match="another resource"):
            await inspection.confirm_exit(_ID, execution, command_sha256)

    with (
        patch.object(DockerExecInspection, "_verify_socket"),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", engine),
    ):
        asyncio.run(check())


@pytest.mark.level("integration")
def test_docker_collect_uses_its_verified_mount_and_keeps_retained_bytes_outside_it(
    detached_docker: DockerAdapter, tmp_path: Path
) -> None:
    runtime = detached_docker.runtime
    assert runtime is not None
    resource = Container(
        "run-123456789abc",
        _ID,
        _IMAGE_ID,
        True,
        "running",
        None,
        False,
        runtime_sha256=runtime.payload.sha256,
    )
    with (
        patch.object(detached_docker, "_require", return_value=resource),
        patch.object(detached_docker, "_verify_runtime_for_execution"),
    ):
        argv, _ = detached_docker.collect_argv(resource, runtime.scratch, "fixture", 8.0)
        assert argv[1:8] == (
            "container",
            "exec",
            "--interactive",
            "--workdir",
            WORKSPACE,
            "--",
            _ID,
        )
        assert argv[-3:] == ("collect", SCRATCH, "fixture")
        with pytest.raises(DockerOwnershipError, match="output mount differs"):
            detached_docker.collect_argv(resource, tmp_path / "foreign", "fixture", 8.0)
    mounted = tmp_path / "mounted"
    mounted.mkdir(mode=0o700)
    path = mounted / "collect.bin"
    original = b"valid sealed collect record"
    path.write_bytes(original)
    path.chmod(0o600)
    retained = tmp_path / "retained.bin"
    receipt = CollectReceipt(
        request="a" * 64, sha256=sha256(original).hexdigest(), size=len(original)
    )
    environment = Mock(spec=Environment)
    environment.directory = mounted

    async def collect() -> None:
        with path.open("r+b") as sender:
            async with Environment._verified_collect_output(
                environment, path, receipt, mounted=True
            ) as verified:
                sender.write(b"changed writer")
                sender.flush()
                assert verified.stream.read() == original
                verified.retain(retained)
                assert os.fstat(sender.fileno()).st_ino != retained.stat().st_ino

    asyncio.run(collect())
    assert retained.read_bytes() == original
    path.unlink()
    assert retained.read_bytes() == original


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="POSIX observer pipes and supervision")
@pytest.mark.parametrize("condition", ["clean", "cancel", "cli-lost", "proof-lost"])
def test_observation_docker_distinguishes_cli_loss_and_child_reap(
    tmp_path: Path, condition: str
) -> None:
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id=_ID,
        ),
        next_fact=0,
        lease_ms=4_000,
    )
    ready = ReadyFrame(
        kind="ready",
        seq=0,
        payload=Ready(source=request.source, requested_start=0, protocol="factory-observation/1"),
    )
    view = ViewFrame(
        kind="view",
        seq=1,
        payload=View(
            control=ObservationView(run_id=request.source.address.run_id, process="unstarted"),
            artifact_head=0,
        ),
    )
    end = EndFrame(kind="end", seq=2, payload=End(reason="lease", sent_until=0))
    pid = tmp_path / "reader.pid"
    proceed = tmp_path / "proceed"
    receiver_code = (
        "import os, time\n"
        "from pathlib import Path\n"
        f"Path({str(pid)!r}).write_text(str(os.getpid()))\n"
        f"os.write(1, {encode_observation_frame(ready)!r})\n"
        f"while not Path({str(proceed)!r}).exists(): time.sleep(.01)\n"
        f"os.write(1, {encode_observation_frame(view) + encode_observation_frame(end)!r})\n"
    )
    child = (sys.executable, "-c", receiver_code)
    wrapper = supervised_observer(sys.executable, child, 3.0, stdin=True)
    cli = ("/bin/sh", "-c", "exit 1") if condition == "cli-lost" else wrapper

    proof_attempted = asyncio.Event()
    proof_saved = asyncio.Event()

    async def initialize() -> None:
        proof_attempted.set()
        if condition == "proof-lost":
            raise DockerError("execution status is unknown")
        await proof_saved.wait()

    async def execute(output: ObservationSession) -> int:
        return await pipe_receiver(
            output,
            cli,
            tmp_path,
            env=None,
            docker=True,
            initialize=None if condition == "cli-lost" else initialize,
        )

    async def proof() -> None:
        async with observation_session(request, execute) as session:
            if condition == "cli-lost":
                await session.receive()
                return
            await proof_attempted.wait()
            first = asyncio.create_task(session.receive())
            if condition == "proof-lost":
                await first
                return
            deadline = time.monotonic() + 1
            while not pid.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert pid.exists() and not first.done()
            proof_saved.set()
            assert await first == ready
            assert pid.exists() and not proceed.exists()
            if condition == "cancel":
                return
            proceed.touch()
            assert await session.receive() == view
            assert await session.receive() == end
            assert await session.receive() is None

    if condition == "cli-lost":
        # Simulate a server that still holds the exec and its stdin after the CLI disappears.
        lingering = supervised_observer(sys.executable, child, 0.75, stdin=True)
        with subprocess.Popen(
            lingering, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL
        ) as remote:
            deadline = time.monotonic() + 0.5
            while not pid.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert pid.exists() and remote.poll() is None
            with pytest.raises(ObservationRetirementUnknown):
                asyncio.run(proof())
            assert remote.poll() is None
            assert remote.wait(timeout=1) == SUPERVISED_FAILURE
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid.read_text()), 0)
    elif condition == "proof-lost":
        with pytest.raises(ObservationRetirementUnknown):
            asyncio.run(proof())
    else:
        asyncio.run(proof())
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="POSIX observer pipes and supervision")
def test_docker_launch_lost_after_acceptance_before_ready(tmp_path: Path) -> None:
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"), resource_id=_ID
        ),
        next_fact=0,
        lease_ms=4_000,
    )
    gate = tmp_path / "allow-ready"
    child = (
        sys.executable,
        "-c",
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "print(os.getpid(), file=sys.stderr, flush=True)\n"
        "while not Path(sys.argv[1]).exists(): time.sleep(.01)\n"
        "print('late Ready', flush=True)\n",
        str(gate),
    )

    async def proof() -> None:
        remote: asyncio.subprocess.Process | None = None
        reader: int | None = None
        launches = 0

        async def execute(output: ObservationSession) -> int:
            nonlocal remote, reader, launches
            launches += 1
            remote = await asyncio.create_subprocess_exec(
                *supervised_observer(sys.executable, child, 2.0, stdin=True),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            assert remote.stderr is not None
            reader = int(await asyncio.wait_for(remote.stderr.readline(), timeout=1.5))
            assert not gate.exists()
            # The same command attempt owns the accepted child. Losing its CLI
            # leaves provider stdin held and cannot confirm remote retirement.
            assert remote.returncode is None
            os.kill(reader, 0)
            try:
                return await pipe_receiver(
                    output, ("/bin/sh", "-c", "exit 1"), tmp_path, env=None, docker=True
                )
            finally:
                assert remote.returncode is None
                os.kill(reader, 0)

        try:
            with pytest.raises(ObservationRetirementUnknown):
                async with observation_session(request, execute) as session:
                    await session.receive()
            assert launches == 1 and reader is not None
            assert remote is not None and remote.stdout is not None
            assert await asyncio.wait_for(remote.wait(), timeout=3) == SUPERVISED_FAILURE
            gate.touch()
            assert await asyncio.wait_for(remote.stdout.read(), timeout=1) == b""
            with pytest.raises(ProcessLookupError):
                os.kill(reader, 0)
        finally:
            gate.touch()
            if remote is not None:
                # Only the session started with start_new_session above owns this group.
                if remote.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(remote.pid, signal.SIGKILL)
                if remote.stdin is not None:
                    remote.stdin.close()
                await asyncio.wait_for(remote.wait(), timeout=1)

    asyncio.run(proof())


@pytest.mark.level("unit")
def test_observation_owner_close_does_not_interrupt_retirement_already_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("factory.isolated_runs.observation_transport.FIRST_FRAME_SECONDS", 0.01)
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id=_ID,
        ),
        next_fact=0,
        lease_ms=200,
    )

    async def proof() -> None:
        closing, release, retired = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def execute(output: ObservationSession) -> int:
            output.started()
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                retired.set()
            return 0

        async with observation_session(request, execute):
            # Let the first-frame deadline initiate teardown before the owner closes the session.
            await asyncio.wait_for(closing.wait(), timeout=1)
            asyncio.get_running_loop().call_later(0.025, release.set)
        assert retired.is_set()

    asyncio.run(proof())


@pytest.mark.level("unit")
@pytest.mark.parametrize("confirmed", [False, True])
def test_observation_retirement_survives_repeated_owner_cancellation(confirmed: bool) -> None:
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id=_ID,
        ),
        next_fact=0,
        lease_ms=200,
    )

    async def proof() -> None:
        running, retiring, release, finished = (asyncio.Event() for _ in range(4))

        async def execute(output: ObservationSession) -> int:
            output.started()
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                retiring.set()
                await release.wait()
                finished.set()
                if not confirmed:
                    raise ObservationRetirementUnknown()
            return 0

        async def owner() -> None:
            async with observation_session(request, execute):
                await asyncio.Event().wait()

        task = asyncio.create_task(owner())
        await asyncio.wait_for(running.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(retiring.wait(), timeout=1)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        expected = asyncio.CancelledError if confirmed else ObservationRetirementUnknown
        with pytest.raises(expected):
            await asyncio.wait_for(task, timeout=1)
        assert finished.is_set()

    asyncio.run(proof())
