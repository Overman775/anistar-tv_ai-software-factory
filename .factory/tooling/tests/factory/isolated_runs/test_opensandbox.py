"""Check OpenSandbox control-plane identity and trust before data-plane operations."""

import asyncio
import io
import json
import logging
import ssl
import tarfile
import time
import unittest
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from functools import partial
from inspect import isawaitable
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from opensandbox.adapters.download_response import iter_async_response_bytes
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxError
from opensandbox.models.execd import (
    CommandStatus,
    Execution,
    ExecutionHandlers,
    ExecutionInit,
    ExecutionLogs,
    OutputMessage,
    RunCommandOpts,
)
from opensandbox.models.sandboxes import (
    PagedSandboxInfos,
    PaginationInfo,
    PlatformSpec,
    SandboxImageSpec,
    SandboxInfo,
    SandboxStatus,
)
from pydantic_ai.workspaces import CommandResult, WorkspaceRef
from pydantic_ai_harness.opensandbox_sandbox import OpenSandboxBackend

from factory.contracts.admission import WorkerScope
from factory.contracts.runs import FactPage, FactSource, LedgerFact, RunAddress, ledger_source_id
from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.install_source import OwnedFile
from factory.installation import write_receipt
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import FrozenIntake, JournalStatus, ObserverReservation
from factory.isolated_runs.docker import SCRATCH, WORKSPACE
from factory.isolated_runs.environment import Resource
from factory.isolated_runs.observation_sessions import ObservationSessions, RecordExecution, Session
from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    End,
    EndFrame,
    ObservationError,
    ObservationRequest,
    PageFrame,
    Pulse,
    PulseFrame,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
)
from factory.isolated_runs.observation_transport import (
    ObservationRetirementUnknown,
    ObservationSession,
    ReceiverOutput,
    observation_session,
)
from factory.isolated_runs.observer import (
    SUPERVISED_CANCEL,
    SUPERVISED_FAILURE,
    ObserverWorkspaceUnavailable,
    observer_command,
)
from factory.isolated_runs.opensandbox import (
    OpenSandboxAccessError,
    OpenSandboxAdapter,
    OpenSandboxCommandError,
    OpenSandboxCreateCleaned,
    OpenSandboxCreateUnknown,
    OpenSandboxCreateUnsent,
    OpenSandboxOwnershipError,
    OpenSandboxPolicyError,
    OpenSandboxUnavailable,
    SandboxResource,
    SandboxRuntime,
    _CollectBody,
    _follow_command,
    _sdk_context,
    _Transport,
)
from factory.isolated_runs.probe_deadline import probe_deadline
from factory.isolated_runs.receiver_records import ObservationView
from factory.isolated_runs.runtime_payload import RECEIVER_RUNTIME_MODULES, select_runtime_payload
from factory.locations import DirectoryIdentity, Installation
from factory.paths import LOCAL_METHOD
from factory.runtime.contracts import LockedGraph
from factory.runtime.workflow_core import digest, graph_identity

RUN = "run-0123456789ab"
RESOURCE = "sandbox-test-resource"
MARKER = "fixture-control-key"
IMAGE = "example.invalid/factory@sha256:" + "a" * 64
LIFECYCLE = f"/v1/sandboxes/{RESOURCE}"
RECEIVER = "engine/factory/isolated_runs/receiver.py"


def _adapter(egress_targets: tuple[str, ...] = (), /, **environment: str) -> OpenSandboxAdapter:
    return OpenSandboxAdapter(
        endpoint="https://sandbox.example.invalid",
        api_key=MARKER,
        tls=ssl.create_default_context(),
        project_id="fixture-project",
        credential_names=tuple(environment),
        control_key_env="FIXTURE_SANDBOX_API_KEY",
        credential_environment=environment,
        egress_targets=egress_targets,
    )


def _info(identifier: str = RESOURCE, *, owner: str = "fixture-project") -> SandboxInfo:
    return SandboxInfo.model_validate(
        {
            "id": identifier,
            "status": SandboxStatus(state="Running"),
            "entrypoint": ["sleep", "infinity"],
            "created_at": "2026-01-01T00:00:00Z",
            "image": SandboxImageSpec(IMAGE),
            "platform": PlatformSpec(os="linux", arch="amd64"),
            "metadata": {"io.overfactory.project": owner, "io.overfactory.run": RUN},
        }
    )


def _lifecycle_json(*, owner: str = "fixture-project") -> dict[str, object]:
    return {
        "id": RESOURCE,
        "status": {"state": "Running"},
        "entrypoint": ["sleep", "infinity"],
        "createdAt": "2026-01-01T00:00:00Z",
        "image": {"uri": IMAGE},
        "platform": {"os": "linux", "arch": "amd64"},
        "metadata": {"io.overfactory.project": owner, "io.overfactory.run": RUN},
    }


def _page(page: int, *infos: SandboxInfo) -> PagedSandboxInfos:
    return PagedSandboxInfos(
        sandbox_infos=list(infos),
        pagination=PaginationInfo(
            page=page, page_size=100, total_items=2, total_pages=2, has_next_page=page == 1
        ),
    )


async def _slow(label: str, cancelled: list[str], *args: object, **kwargs: object) -> None:
    try:
        await asyncio.sleep(0.5)
    except asyncio.CancelledError:
        cancelled.append(label)
        raise


@pytest.fixture
def detached_installation(
    tmp_path: Path,
) -> tuple[Binding, SandboxRuntime, dict[str, OwnedFile]]:
    home = tmp_path.resolve() / "installation"
    home.mkdir(mode=0o700)
    method = home / LOCAL_METHOD
    owned: dict[str, OwnedFile] = {}
    for name in (
        *(f"engine/factory/isolated_runs/{name}" for name in RECEIVER_RUNTIME_MODULES),
        "engine/bootstrap.py",
        "engine/requirements.txt",
        "factories/current/graphs/implement.yaml",
        "factories/current/integrations/acpx/integration.yaml",
        "cache/acpx/auth.json",
        "projects/other/state.sqlite3",
    ):
        member = home / name
        member.parent.mkdir(parents=True, exist_ok=True)
        data = name.encode()
        member.write_bytes(data)
        mode = 0o755 if name == "engine/bootstrap.py" else 0o644
        member.chmod(mode)
        owned[name] = OwnedFile(name, mode, digest(data))
    info = home.stat()
    identity = DirectoryIdentity(path=str(home), device=info.st_dev, inode=info.st_ino)
    write_receipt(
        home,
        {
            "version": 1,
            "origin": {"kind": "fixture"},
            "source_sha256": "a" * 64,
            "home": str(home),
            "directory": identity.physical_key,
            "ready": True,
            "files": owned,
        },
    )
    graph: LockedGraph = {
        "nodes": [],
        "tasks": {},
        "agents": {},
        "sources": {},
        "after_archive": "teacher",
    }
    intake = FrozenIntake(
        proposal_id="d" * 64,
        graph=graph,
        graph_sha256=graph_identity(graph),
        policy_sha256="c" * 64,
        source_files={},
    )
    scope = WorkerScope(
        address=RunAddress(factory_id="fixture-project", run_id=RUN),
        resource_id=RESOURCE,
        start_attempt_id="1" * 32,
    )
    binding = Binding(
        run_id=RUN,
        workspace=WORKSPACE,
        config_path="factory.yaml",
        mode="container",
        opensandbox=True,
        task="fixture",
        resource_id=RESOURCE,
        start_attempt_id=scope.start_attempt_id,
        worker_scope=scope,
        intake=intake,
        base_sha="a" * 40,
    )
    payload = select_runtime_payload(
        Installation(identity, home / "engine", method, False),
        graph_sha256=intake.graph_sha256,
        policy_sha256=intake.policy_sha256,
        integrations=("acpx",),
    )
    return binding, SandboxRuntime(payload, home, IMAGE), owned


@pytest.mark.level("integration")
def test_detached_prepare_delivers_owned_payload_before_project(
    detached_installation: tuple[Binding, SandboxRuntime, dict[str, OwnedFile]],
) -> None:
    binding, runtime, owned = detached_installation
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    effects: list[str] = []
    checkpoint = Mock()
    with (
        patch.object(adapter, "verify_egress", side_effect=lambda _: effects.append("egress")),
        patch.object(adapter, "_credentials") as credentials,
        patch.object(adapter, "call") as command,
        patch.object(adapter, "upload", side_effect=lambda *_a, **_k: effects.append("project")),
        patch.object(
            adapter, "write_file", side_effect=lambda _, target, *_a, **_k: effects.append(target)
        ) as writes,
    ):
        result = adapter.prepare(
            resource,
            Path("unused.bundle"),
            base_commit="a" * 40,
            base_tree="b" * 40,
            bundle_ref="refs/heads/base",
            config_path=binding.config_path,
            binding=binding,
            checkpoint=checkpoint,
            runtime=runtime,
        )
    assert effects == [
        "egress",
        f"{SCRATCH}/runtime.tar",
        "project",
        "egress",
        f"{SCRATCH}/start.json",
    ]
    assert result["runtime_payload_sha256"] == runtime.payload.sha256
    assert result["last_preparation_stage"] == "profile-check"
    credentials.assert_not_called()
    packaged = [
        invocation.args[1]
        for invocation in command.call_args_list
        if invocation.args[1][0] == "/opt/factory-runtime/bin/python"
    ]
    assert [invocation[7] for invocation in packaged] == ["--help", "remote-preflight"]
    prepared = command.call_args.args[1]
    assert prepared[0] == "/opt/factory-runtime/bin/python"
    assert prepared[5:] == (
        f"{SCRATCH}/runtime/engine",
        runtime.payload.sha256,
        "remote-preflight",
        SCRATCH,
    )
    assert command.call_args.kwargs["checkpoint"] is checkpoint
    with tarfile.open(fileobj=io.BytesIO(writes.call_args_list[0].args[2])) as archive:
        names = set(archive.getnames())
        assert names == {"payload.sha256", *(entry.path for entry in runtime.payload.files)}
        assert names.isdisjoint({"cache/acpx/auth.json", "projects/other/state.sqlite3"})
        for name in names - {"payload.sha256"}:
            assert archive.getmember(name).mode == owned[name].mode
            member = archive.extractfile(name)
            assert member is not None and digest(member.read()) == owned[name].sha256


@pytest.mark.level("integration")
@pytest.mark.parametrize("changed", ["resource", "image", "policy", "workspace", "bytes", "lock"])
def test_detached_prepare_refuses_unbound_inputs_before_transfer(
    detached_installation: tuple[Binding, SandboxRuntime, dict[str, OwnedFile]], changed: str
) -> None:
    binding, runtime, _ = detached_installation
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    if changed == "resource":
        resource = replace(resource, id="other-resource")
    elif changed == "image":
        resource = replace(resource, image_id="sha256:" + "f" * 64)
    elif changed == "policy":
        assert binding.intake is not None
        binding = binding.model_copy(
            update={"intake": binding.intake.model_copy(update={"policy_sha256": "f" * 64})}
        )
    elif changed == "workspace":
        binding = binding.model_copy(update={"workspace": "/unbound-workspace"})
    elif changed == "bytes":
        (runtime.installation_root / RECEIVER).write_bytes(b"changed fixture")
    with (
        patch.object(adapter, "verify_egress"),
        patch.object(
            adapter,
            "call",
            side_effect=OpenSandboxCommandError(1) if changed == "lock" else None,
        ) as run_command,
        patch.object(adapter, "upload") as upload,
        patch.object(adapter, "write_file") as write,
        pytest.raises((OpenSandboxPolicyError, OpenSandboxOwnershipError)),
    ):
        adapter.prepare(
            resource,
            Path("unused.bundle"),
            base_commit="a" * 40,
            base_tree="b" * 40,
            bundle_ref="refs/heads/base",
            config_path=binding.config_path,
            binding=binding,
            checkpoint=lambda: None,
            runtime=runtime,
        )
    if changed == "lock":
        run_command.assert_called_once()
    else:
        run_command.assert_not_called()
    upload.assert_not_called()
    write.assert_not_called()


@pytest.mark.level("integration")
def test_archive_download_reset_retains_previous_file_until_success(tmp_path: Path) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    target = tmp_path / "receiver.log"
    target.write_bytes(b"previous")

    async def chunks(*, reset: bool) -> AsyncIterator[bytes]:
        yield b"complete "
        if reset:
            raise OpenSandboxUnavailable("fixture connection reset")
        yield b"receipt"

    files = AsyncMock()
    files.read_bytes_stream.side_effect = [chunks(reset=True), chunks(reset=False)]
    backend = AsyncMock()
    backend.get_sandbox.return_value.files = files

    with (
        patch.object(adapter, "_attached") as attached,
        patch.object(adapter, "_call"),
    ):
        attached.return_value.__aenter__.return_value = backend
        with pytest.raises(OpenSandboxUnavailable, match="connection reset"):
            adapter.download(resource, f"{SCRATCH}/receiver.log", target)
        assert target.read_bytes() == b"previous"
        assert list(tmp_path.iterdir()) == [target]
        adapter.download(resource, f"{SCRATCH}/receiver.log", target)
    assert target.read_bytes() == b"complete receipt"
    assert [call.args[0] for call in attached.call_args_list] == [resource, resource]


@pytest.mark.level("integration")
class AdapterTests(unittest.TestCase):
    def test_observe_sends_only_identity_endpoint_and_fixed_foreground_command(self) -> None:
        resource = _adapter()._resource(_info(), RUN, RESOURCE)
        lifecycle = LIFECYCLE
        proxy = f"/v1/sandboxes/{RESOURCE}/proxy/44772"
        requests: list[tuple[str, str]] = []

        async def send(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "sandbox.example.invalid")
            self.assertEqual(request.headers["OPEN-SANDBOX-API-KEY"], MARKER)
            key = request.method, request.url.path
            requests.append(key)
            if key == ("GET", lifecycle):
                return httpx.Response(200, json=_lifecycle_json())
            if key in {
                ("GET", f"{lifecycle}/endpoints/44772"),
                ("GET", f"{lifecycle}/endpoints/18080"),
            }:
                self.assertEqual(request.url.params["use_server_proxy"], "true")
                return httpx.Response(200, json={"endpoint": f"sandbox.example.invalid{proxy}"})
            self.assertEqual(key, ("POST", f"{proxy}/command"))
            body = json.loads(request.content)
            self.assertEqual(body["argv"], list(observer_command(WORKSPACE, SCRATCH)))
            self.assertEqual(body["cwd"], "/")
            self.assertGreater(body["timeout"], 0)
            self.assertLessEqual(body["timeout"], 8000)
            self.assertEqual(set(body), {"argv", "cwd", "timeout"})
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=(
                    'data: {"type":"stdout","text":"{\\"observed\\":true}","timestamp":1}\n\n'
                    'data: {"type":"execution_complete","timestamp":2}\n\n'
                ),
            )

        with (
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send),
            patch("factory.isolated_runs.opensandbox.OpenSandboxBackend") as harness,
        ):
            self.assertEqual(_adapter().observe(resource), '{"observed":true}')
        harness.assert_not_called()
        self.assertEqual(
            requests,
            [
                ("GET", lifecycle),
                ("GET", f"{lifecycle}/endpoints/44772"),
                ("GET", f"{lifecycle}/endpoints/18080"),
                ("POST", f"{proxy}/command"),
            ],
        )

    def test_observe_requires_current_identity_and_reports_missing_workspace(self) -> None:
        adapter = _adapter()
        resource = adapter._resource(_info(), RUN, RESOURCE)
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info(owner="another-project")
        sandbox = AsyncMock()
        sandbox.__aenter__.return_value = sandbox
        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch(
                "factory.isolated_runs.opensandbox.Sandbox.connect", return_value=sandbox
            ) as connect,
        ):
            with self.assertRaises(OpenSandboxOwnershipError):
                adapter.observe(resource)
            connect.assert_not_awaited()
            manager.get_sandbox_info.return_value = _info()
            sandbox.commands.run.return_value = Execution(
                exit_code=0,
                logs=ExecutionLogs(
                    stdout=[
                        OutputMessage(
                            text="overfactory-observer:workspace-unavailable\n", timestamp=1
                        )
                    ]
                ),
            )
            with self.assertRaises(ObserverWorkspaceUnavailable):
                adapter.observe(resource)
        sandbox.commands.run.assert_awaited_once()
        sandbox.__aexit__.assert_awaited_once()

    def test_observe_passes_remaining_budget_and_redacts_whole_stderr(self) -> None:
        now = 100.0
        adapter = _adapter(OPENAI_API_KEY="fixture-model-key")
        resource = adapter._resource(_info(), RUN, RESOURCE)
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        sandbox = AsyncMock()
        sandbox.__aenter__.return_value = sandbox
        sandbox.commands.run.return_value = Execution(
            exit_code=2,
            logs=ExecutionLogs(
                stderr=[
                    OutputMessage(text="failed: fixture-", timestamp=1),
                    OutputMessage(text="model-key", timestamp=2),
                    OutputMessage(
                        text=f" on https://sandbox.example.invalid using {MARKER}", timestamp=3
                    ),
                ]
            ),
        )

        async def inspect(identifier: str) -> SandboxInfo:
            nonlocal now
            self.assertEqual(identifier, RESOURCE)
            now += 2
            return _info()

        async def attach(*args: object, **kwargs: object) -> object:
            nonlocal now
            now += 3
            return sandbox

        manager.get_sandbox_info.side_effect = inspect
        with (
            patch("factory.isolated_runs.probe_deadline.time.monotonic", side_effect=lambda: now),
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch(
                "factory.isolated_runs.opensandbox.Sandbox.connect", side_effect=attach
            ) as connect,
            probe_deadline(108),
            self.assertRaises(OpenSandboxCommandError) as caught,
        ):
            adapter.observe(resource)
        self.assertEqual(connect.call_args.kwargs["connect_timeout"], timedelta(seconds=6))
        self.assertTrue(connect.call_args.kwargs["skip_health_check"])
        self.assertEqual(
            sandbox.commands.run.call_args.kwargs["opts"].timeout, timedelta(seconds=3)
        )
        self.assertEqual(
            caught.exception.stderr, "failed: [redacted] on [redacted] using [redacted]"
        )

    def test_diagnostic_observe_cancels_execution_at_deadline(self) -> None:
        adapter = _adapter()
        resource = adapter._resource(_info(), RUN, RESOURCE)
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info()
        sandbox = AsyncMock()
        sandbox.__aenter__.return_value = sandbox
        cancelled: list[str] = []
        sandbox.commands.run.side_effect = partial(_slow, "observer", cancelled)
        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch("factory.isolated_runs.opensandbox.Sandbox.connect", return_value=sandbox),
            probe_deadline(time.monotonic() + 0.1),
            self.assertRaises(TimeoutError),
        ):
            adapter.observe(resource)
        self.assertEqual(cancelled, ["observer"])
        sandbox.__aexit__.assert_awaited_once()

    def test_diagnostic_inspect_bounds_open_request_and_close(self) -> None:
        adapter = _adapter()
        for phase in ("open", "request", "close"):
            cancelled: list[str] = []
            manager = AsyncMock()
            manager.__aenter__.return_value = manager
            manager.get_sandbox_info.return_value = _info()

            with (
                self.subTest(phase=phase),
                patch("factory.isolated_runs.opensandbox.SandboxManager.create") as create,
                probe_deadline(time.monotonic() + 0.1),
            ):
                create.return_value = manager
                slow_operation = {
                    "open": create,
                    "request": manager.get_sandbox_info,
                    "close": manager.__aexit__,
                }[phase]
                slow_operation.side_effect = partial(_slow, phase, cancelled)
                with self.assertRaises(TimeoutError):
                    adapter.inspect(RUN, RESOURCE)
                self.assertEqual(cancelled, [phase])

    def test_diagnostic_call_gives_harness_only_time_left_after_attachment(self) -> None:
        now = 100.0
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        backend = AsyncMock()
        backend.run.return_value = CommandResult(exit_code=0, stdout="done", stderr="")
        resource = SandboxResource(
            RESOURCE, RUN, IMAGE, image_id="sha256:" + "a" * 64, platform="linux/amd64"
        )

        async def inspect(sandbox_id: str) -> SandboxInfo:
            nonlocal now
            self.assertEqual(sandbox_id, RESOURCE)
            now += 2
            return _info()

        async def attach() -> None:
            nonlocal now
            now += 1

        manager.get_sandbox_info.side_effect = inspect
        backend.get_sandbox.side_effect = attach
        with (
            patch("factory.isolated_runs.probe_deadline.time.monotonic", side_effect=lambda: now),
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch(
                "factory.isolated_runs.opensandbox.OpenSandboxBackend", return_value=backend
            ) as create,
            probe_deadline(108.0),
        ):
            adapter = _adapter()
            self.assertEqual(adapter.inspect(RUN, RESOURCE), resource)
            self.assertEqual(adapter.call(resource, ("true",), cwd=None), "done")
        self.assertEqual(create.call_args.kwargs["connection"].request_timeout.total_seconds(), 6)
        backend.get_sandbox.assert_awaited_once_with()
        backend.run.assert_awaited_once_with(["true"], timeout=3.0)
        backend.aclose.assert_awaited_once_with()

    def test_diagnostic_call_bounds_attachment_execution_and_cleanup(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(
            RESOURCE, RUN, IMAGE, image_id="sha256:" + "a" * 64, platform="linux/amd64"
        )
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info()
        for phase in ("attachment", "command"):
            backend = AsyncMock()
            cancelled: list[str] = []
            target = backend.get_sandbox if phase == "attachment" else backend.run
            target.side_effect = partial(_slow, phase, cancelled)
            backend.aclose.side_effect = partial(_slow, "close", cancelled)
            with (
                self.subTest(phase=phase),
                patch(
                    "factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager
                ),
                patch("factory.isolated_runs.opensandbox.OpenSandboxBackend", return_value=backend),
                probe_deadline(time.monotonic() + 0.1),
                self.assertRaises(TimeoutError),
            ):
                adapter.call(resource, ("true",), cwd=None)
            self.assertEqual(cancelled, [phase, "close"])

    def test_diagnostic_expiry_prevents_further_transport_requests(self) -> None:
        adapter = _adapter()

        async def request() -> None:
            async with adapter._transport() as transport:
                await transport.handle_async_request(
                    httpx.Request("GET", "https://sandbox.example.invalid/v1/sandboxes")
                )

        with (
            patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock
            ) as send,
            probe_deadline(time.monotonic() - 1),
            self.assertRaises(TimeoutError),
        ):
            asyncio.run(request())
        send.assert_not_awaited()

    def test_normal_call_keeps_lazy_attachment_and_configured_timeout(self) -> None:
        resource = SandboxResource(
            RESOURCE, RUN, IMAGE, image_id="sha256:" + "a" * 64, platform="linux/amd64"
        )
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info()
        backend = AsyncMock()
        backend.run.return_value = CommandResult(exit_code=0, stdout="done", stderr="")
        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch(
                "factory.isolated_runs.opensandbox.OpenSandboxBackend", return_value=backend
            ) as create,
        ):
            self.assertEqual(_adapter().call(resource, ("true",), cwd=None, timeout=17), "done")
        self.assertEqual(create.call_args.kwargs["connection"].request_timeout.total_seconds(), 17)
        backend.run.assert_awaited_once_with(["true"], timeout=17)
        backend.get_sandbox.assert_not_awaited()

    def test_find_reads_all_pages_and_verify_both_ownership_labels(self) -> None:
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.list_sandbox_infos.side_effect = [_page(1, _info()), _page(2, _info("another"))]
        with patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager):
            found = _adapter().find(RUN)
            self.assertEqual([resource.id for resource in found], [RESOURCE, "another"])
            self.assertEqual(found[0].platform, "linux/amd64")
            self.assertEqual(found[0].image_id, "sha256:" + "a" * 64)
            (query,) = manager.list_sandbox_infos.await_args_list[1].args
            self.assertEqual(query.page, 2)
            self.assertEqual(
                query.metadata,
                {"io.overfactory.project": "fixture-project", "io.overfactory.run": RUN},
            )
            manager.list_sandbox_infos.side_effect = [_page(1), _page(2, _info(owner="another"))]
            with self.assertRaises(OpenSandboxOwnershipError):
                _adapter().find(RUN)

    def test_missing_requires_authoritative_lifecycle_404(self) -> None:
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        with patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager):
            manager.get_sandbox_info.side_effect = SandboxApiException("not found", status_code=404)
            with self.assertRaises(OpenSandboxUnavailable):
                _adapter().inspect(RUN, RESOURCE)
            self.assertIs(manager.__aexit__.await_args.args[-3], SandboxApiException)
            manager.get_sandbox_info.side_effect = SandboxApiException(
                status_code=404, error=SandboxError("DOCKER::SANDBOX_NOT_FOUND")
            )
            self.assertIsNone(_adapter().inspect(RUN, RESOURCE))
            manager.get_sandbox_info.side_effect = SandboxApiException(
                status_code=401, message=MARKER
            )
            with self.assertRaises(OpenSandboxAccessError) as failure:
                _adapter().inspect(RUN, RESOURCE)
            self.assertNotIn(MARKER, str(failure.exception))

    def test_create_without_ttl_and_close_without_killing(self) -> None:
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info()
        sandbox = AsyncMock()
        sandbox.__aenter__.return_value = sandbox
        sandbox.id = RESOURCE
        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch(
                "factory.isolated_runs.opensandbox.Sandbox.create", return_value=sandbox
            ) as create,
        ):
            resource = _adapter().create(RUN, IMAGE)
        self.assertEqual(resource.id, RESOURCE)
        self.assertIsNone(create.call_args.kwargs["timeout"])
        self.assertTrue(create.call_args.kwargs["connection_config"].use_server_proxy)
        self.assertEqual(
            create.call_args.kwargs["connection_config"].request_timeout.total_seconds(), 30
        )
        self.assertEqual(create.call_args.kwargs["network_policy"].default_action, "deny")
        self.assertNotIn("env", create.call_args.kwargs)
        self.assertNotIn("volumes", create.call_args.kwargs)
        self.assertEqual(sandbox.__aexit__.await_count, 1)
        sandbox.destroy.assert_not_called()

    def test_create_connect_failure_is_unsent_but_read_failure_is_unknown(self) -> None:
        with patch.object(
            httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock
        ) as send:
            send.side_effect = httpx.ConnectError("connection unavailable")
            with self.assertRaises(OpenSandboxCreateUnsent):
                _adapter().create(RUN, IMAGE)
            send.assert_awaited_once()
            send.reset_mock(side_effect=True)
            send.side_effect = httpx.ReadError("server may create the resource")
            with self.assertRaises(OpenSandboxCreateUnknown):
                _adapter().create(RUN, IMAGE)
            send.assert_awaited_once()

    def test_failed_create_initialization_requires_confirmed_sdk_cleanup(self) -> None:
        adapter = _adapter()
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.side_effect = SandboxApiException(
            status_code=404, error=SandboxError("DOCKER::SANDBOX_NOT_FOUND")
        )

        async def initialize(*args: object, **kwargs: object) -> None:
            config = kwargs["connection_config"]
            assert isinstance(config, ConnectionConfig) and config.transport is not None
            await config.transport.handle_async_request(
                httpx.Request("POST", "https://sandbox.example.invalid/v1/sandboxes")
            )
            try:
                await config.transport.handle_async_request(
                    httpx.Request(
                        "DELETE", f"https://sandbox.example.invalid/v1/sandboxes/{RESOURCE}"
                    )
                )
            except httpx.ReadError:
                pass
            raise SandboxApiException(status_code=500)

        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            patch("factory.isolated_runs.opensandbox.Sandbox.create", side_effect=initialize),
            patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock
            ) as send,
        ):
            send.side_effect = [httpx.Response(202), httpx.Response(204)]
            with self.assertRaises(OpenSandboxCreateCleaned):
                adapter.create(RUN, IMAGE)
            manager.get_sandbox_info.assert_awaited_once_with(RESOURCE)
            manager.get_sandbox_info.reset_mock()
            send.side_effect = [httpx.Response(202), httpx.ReadError("delete response lost")]
            with self.assertRaises(OpenSandboxCreateUnknown):
                adapter.create(RUN, IMAGE)
            manager.get_sandbox_info.assert_not_awaited()

    def test_transport_declines_a_cross_origin_request_before_sending_key(self) -> None:
        adapter = _adapter()
        with patch.object(
            httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock
        ) as send:

            async def attempt() -> None:
                async with adapter._transport() as transport:
                    await transport.handle_async_request(
                        httpx.Request(
                            "GET",
                            "https://foreign.example.invalid/",
                            headers={"OPEN-SANDBOX-API-KEY": MARKER},
                        )
                    )

            with self.assertRaisesRegex(ValueError, "pinned origin"):
                asyncio.run(attempt())
            send.assert_not_awaited()

    def test_foreign_resource_is_never_deleted(self) -> None:
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        manager.get_sandbox_info.return_value = _info(owner="another-project")
        with patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager):
            with self.assertRaises(OpenSandboxOwnershipError):
                _adapter().remove(SandboxResource(RESOURCE, RUN, IMAGE))
        manager.kill_sandbox.assert_not_awaited()

    def test_egress_checks_exact_owned_sidecar_over_pinned_https(self) -> None:
        targets = ("models.example.invalid", "packages.example.invalid")

        async def send(
            request: httpx.Request, *, paths: list[str], expected: tuple[str, ...]
        ) -> httpx.Response:
            self.assertEqual(request.url.scheme, "https")
            self.assertEqual(request.url.host, "sandbox.example.invalid")
            self.assertEqual(request.headers["OPEN-SANDBOX-API-KEY"], MARKER)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.content, b"")
            paths.append(request.url.path)
            if request.url.path == LIFECYCLE:
                return httpx.Response(200, json=_lifecycle_json())
            self.assertEqual(request.url.path, f"{LIFECYCLE}/networkpolicy")
            policy: dict[str, object] = {"defaultAction": "deny"}
            if expected:
                policy["egress"] = [{"action": "allow", "target": name} for name in expected]
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "mode": "deny_all",
                    "enforcementMode": "dns+nft",
                    "policy": policy,
                },
            )

        for expected in (targets, ()):
            adapter = _adapter(expected)
            resource = adapter._resource(_info(), RUN, RESOURCE)
            paths: list[str] = []
            with (
                self.subTest(targets=expected),
                patch.object(
                    httpx.AsyncHTTPTransport,
                    "handle_async_request",
                    side_effect=partial(send, paths=paths, expected=expected),
                ),
                patch("factory.isolated_runs.opensandbox.OpenSandboxBackend") as harness,
                patch("factory.isolated_runs.opensandbox.Sandbox.connect") as attach,
            ):
                adapter.verify_egress(resource)
            self.assertEqual(paths, [LIFECYCLE, f"{LIFECYCLE}/networkpolicy"])
            harness.assert_not_called()
            attach.assert_not_awaited()

    def test_egress_rejects_unconfirmed_or_different_policy(self) -> None:
        targets = ("models.example.invalid", "packages.example.invalid")
        adapter = _adapter(targets)
        resource = adapter._resource(_info(), RUN, RESOURCE)
        expected_rules = [{"action": "allow", "target": name} for name in targets]
        expected = {
            "status": "ok",
            "enforcementMode": "dns+nft",
            "policy": {"defaultAction": "deny", "egress": expected_rules},
        }
        invalid: tuple[dict[str, object], ...] = (
            {"status": "loading"},
            {"enforcementMode": "dns"},
            {"enforcementMode": MARKER},
            {"policy": {"egress": expected_rules}},
            {"policy": {"defaultAction": "allow", "egress": expected_rules}},
            {"policy": {"defaultAction": "deny", "egress": expected_rules[::-1]}},
            {"policy": {"defaultAction": "deny", "egress": [{"action": "allow"}]}},
            {"policy": None},
        )
        for alteration in invalid:
            with (
                self.subTest(alteration=alteration),
                patch.object(
                    httpx.AsyncHTTPTransport,
                    "handle_async_request",
                    side_effect=[
                        httpx.Response(200, json=_lifecycle_json()),
                        httpx.Response(200, json={**expected, **alteration}),
                    ],
                ),
                self.assertRaises(OpenSandboxPolicyError) as caught,
            ):
                adapter.verify_egress(resource)
            self.assertNotIn(MARKER, str(caught.exception))

    def test_egress_refuses_foreign_owner_and_untrusted_responses(self) -> None:
        adapter = _adapter()
        resource = adapter._resource(_info(), RUN, RESOURCE)
        with (
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                return_value=httpx.Response(200, json=_lifecycle_json(owner="foreign-project")),
            ) as send,
            self.assertRaises(OpenSandboxOwnershipError),
        ):
            adapter.verify_egress(resource)
        send.assert_awaited_once()

        for status, error in ((302, OpenSandboxPolicyError), (403, OpenSandboxAccessError)):
            with (
                self.subTest(status=status),
                patch.object(
                    httpx.AsyncHTTPTransport,
                    "handle_async_request",
                    side_effect=[
                        httpx.Response(200, json=_lifecycle_json()),
                        httpx.Response(
                            status,
                            headers={"location": "https://untrusted.example.invalid"},
                            text=MARKER,
                        ),
                    ],
                ) as send,
                self.assertRaises(error) as caught,
            ):
                adapter.verify_egress(resource)
            self.assertEqual(send.await_count, 2)
            self.assertNotIn(MARKER, str(caught.exception))

    def test_egress_policy_read_is_bounded_by_shared_deadline(self) -> None:
        adapter = _adapter()
        resource = adapter._resource(_info(), RUN, RESOURCE)
        cancelled: list[str] = []

        async def send(request: httpx.Request) -> httpx.Response:
            if request.url.path == LIFECYCLE:
                return httpx.Response(200, json=_lifecycle_json())
            await _slow("egress", cancelled)
            return httpx.Response(500)

        with (
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send),
            probe_deadline(time.monotonic() + 0.1),
            self.assertRaisesRegex(OpenSandboxPolicyError, "timed out"),
        ):
            adapter.verify_egress(resource)
        self.assertEqual(cancelled, ["egress"])

    def test_missing_egress_evidence_sends_no_bundle_or_auth(self) -> None:
        adapter = _adapter(OPENAI_API_KEY="fixture-model-key")
        resource = adapter._resource(_info(), RUN, RESOURCE)
        binding = Binding(
            run_id=RUN,
            workspace="/workspace",
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id=RESOURCE,
        )
        with (
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                side_effect=[
                    httpx.Response(200, json=_lifecycle_json()),
                    httpx.Response(
                        200,
                        json={
                            "status": "ok",
                            "mode": "deny_all",
                            "policy": {"defaultAction": "deny"},
                        },
                    ),
                ],
            ),
            patch.object(adapter, "upload") as upload,
            patch.object(adapter, "write_file") as write,
            self.assertRaisesRegex(OpenSandboxPolicyError, "dns\\+nft enforcement"),
        ):
            adapter.prepare(
                resource,
                Path("unused.bundle"),
                base_commit="a" * 40,
                base_tree="b" * 40,
                bundle_ref="refs/heads/base",
                config_path=binding.config_path,
                binding=binding,
                checkpoint=lambda: None,
            )
        upload.assert_not_called()
        write.assert_not_called()

    def test_prepare_checks_for_stop_after_policy_before_loading_credentials(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        binding = Binding(
            run_id=RUN,
            workspace=WORKSPACE,
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id=RESOURCE,
        )
        checkpoint = Mock(side_effect=ValueError("fixture stop"))
        with (
            patch.object(adapter, "verify_egress") as verify,
            patch.object(adapter, "_credentials") as credentials,
            self.assertRaisesRegex(ValueError, "fixture stop"),
        ):
            adapter.prepare(
                resource,
                Path("unused.bundle"),
                base_commit="a" * 40,
                base_tree="b" * 40,
                bundle_ref="refs/heads/base",
                config_path=binding.config_path,
                binding=binding,
                checkpoint=checkpoint,
            )
        verify.assert_called_once_with(resource)
        checkpoint.assert_called_once_with()
        credentials.assert_not_called()

    def test_managed_preparation_never_reads_or_transfers_host_credentials(self) -> None:
        adapter = _adapter(OPENAI_API_KEY="fixture-model")
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture-project", run_id=RUN),
            resource_id=RESOURCE,
            start_attempt_id="1" * 32,
        )
        binding = Binding(
            run_id=RUN,
            workspace=WORKSPACE,
            config_path=".factory/factory.yaml",
            mode="container",
            opensandbox=True,
            task="fixture",
            resource_id=RESOURCE,
            start_attempt_id=scope.start_attempt_id,
            worker_scope=scope,
        )
        with (
            patch.object(adapter, "verify_egress"),
            patch.object(adapter, "_credentials") as credentials,
            patch.object(adapter, "call", return_value="yes\n") as call,
            patch.object(adapter, "upload"),
            patch.object(adapter, "write_file") as write,
        ):
            adapter.prepare(
                resource,
                Path("unused.bundle"),
                base_commit="a" * 40,
                base_tree="b" * 40,
                bundle_ref="refs/heads/base",
                config_path=binding.config_path,
                binding=binding,
                checkpoint=lambda: None,
            )
        credentials.assert_not_called()
        self.assertEqual([item.args[1] for item in write.call_args_list], [f"{SCRATCH}/start.json"])
        self.assertIn("remote-preflight", call.call_args.args[1])

    def test_preparation_checks_stop_before_remote_mutations(self) -> None:
        adapter = _adapter(OPENAI_API_KEY="fixture-model")
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        binding = Binding(
            run_id=RUN,
            workspace=WORKSPACE,
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id=RESOURCE,
        )
        checkpoint = Mock()
        with (
            patch.object(adapter, "verify_egress"),
            patch.object(adapter, "call", return_value="") as commands,
            patch.object(adapter, "upload"),
            patch.object(adapter, "write_file"),
        ):
            adapter.prepare(
                resource,
                Path("unused.bundle"),
                base_commit="a" * 40,
                base_tree="b" * 40,
                bundle_ref="refs/heads/base",
                config_path=binding.config_path,
                binding=binding,
                checkpoint=checkpoint,
                overlay={binding.config_path: b"fixture"},
            )
        self.assertEqual(
            [
                call.args[1][0]
                for call in commands.call_args_list
                if call.kwargs.get("checkpoint") is checkpoint
            ],
            ["install", "mkdir", "sh", "sh", ".factory/tooling/bin/cli", "/usr/bin/env"],
        )

    def test_approval_cannot_transfer_control_key_by_alias_or_value(self) -> None:
        for name, secret in (
            ("OPENAI_API_KEY", MARKER),
            ("FIXTURE_SANDBOX_API_KEY", "other-value"),
            ("GITHUB_TOKEN", "fixture-publish-key"),
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(OpenSandboxPolicyError, "forbidden"),
            ):
                _adapter(**{name: secret})._credentials()
        self.assertEqual(
            _adapter(OPENAI_API_KEY="fixture-model-key")._credentials(),
            {
                "OPENAI_API_KEY": "fixture-model-key",
            },
        )

    def test_archive_and_control_reads_cannot_export_raw_credentials_or_logs(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        with patch.object(adapter, "_attached") as connect:
            for file in (
                "model-env.json",
                "codex-home/auth.json",
                "receiver.stderr",
                "journal.sqlite3",
                "review.sqlite3",
                "collect.bin",
            ):
                path = f"/factory-run/{file}"
                with self.subTest(path=path):
                    with self.assertRaises(OpenSandboxPolicyError):
                        adapter.read_file(resource, path)
                    with self.assertRaises(OpenSandboxPolicyError):
                        adapter.download(resource, path, Path("unused"))
        connect.assert_not_called()

    def test_upload_uses_private_permissions_and_atomic_publish(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        backend = AsyncMock()
        sandbox = backend.get_sandbox.return_value
        sandbox.files = AsyncMock()

        @asynccontextmanager
        async def attached(*args: object, **kwargs: object) -> AsyncIterator[AsyncMock]:
            yield backend

        with patch.object(adapter, "_attached", attached), patch.object(adapter, "_call") as run:
            adapter.write_file(resource, "/factory-run/transport-probe.txt", b"hello")
        sandbox.files.write_file.assert_awaited_once()
        call = sandbox.files.write_file.await_args
        self.assertEqual(call.kwargs, {"mode": 600})
        temporary, data = call.args
        self.assertTrue(temporary.startswith("/factory-run/transport-probe.txt.pending-"))
        self.assertEqual(data, b"hello")
        self.assertIn("sha256sum", run.await_args_list[1].args[1][2])
        self.assertEqual(run.await_args_list[1].args[1][-1], "/factory-run/transport-probe.txt")

    def test_stale_preparation_upload_never_sends_or_publishes_after_stop(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        backend = AsyncMock()
        sandbox = backend.get_sandbox.return_value
        sandbox.files = AsyncMock()

        @asynccontextmanager
        async def attached(*args: object, **kwargs: object) -> AsyncIterator[AsyncMock]:
            yield backend

        target = "/factory-run/model-env.json"
        for after_upload in (False, True):
            sandbox.files.reset_mock()
            effects = [None] if after_upload else []
            checkpoint = Mock(side_effect=[*effects, ValueError("fixture stop")])
            with (
                self.subTest(after_upload=after_upload),
                patch.object(adapter, "_attached", attached),
                patch.object(adapter, "_call") as run,
                self.assertRaisesRegex(ValueError, "fixture stop"),
            ):
                adapter.write_file(resource, target, b"synthetic", checkpoint=checkpoint)
            self.assertIn("realpath", run.await_args_list[0].args[1][2])
            if after_upload:
                sandbox.files.write_file.assert_awaited_once()
                temporary = sandbox.files.write_file.await_args.args[0]
                self.assertTrue(temporary.startswith(f"{target}.pending-"))
                self.assertEqual(run.await_count, 2)
                self.assertEqual(run.await_args_list[1].args[1], ("rm", "-f", "--", temporary))
            else:
                sandbox.files.write_file.assert_not_awaited()
                run.assert_awaited_once()

    def test_preparation_command_rechecks_stop_after_harness_attachment(self) -> None:
        adapter = _adapter()
        resource = SandboxResource(RESOURCE, RUN, IMAGE)
        backend = AsyncMock()

        @asynccontextmanager
        async def attached(*args: object, **kwargs: object) -> AsyncIterator[AsyncMock]:
            yield backend

        def checkpoint() -> None:
            backend.get_sandbox.assert_awaited_once_with()
            raise ValueError("fixture stop during attachment")

        with (
            patch.object(adapter, "_attached", attached),
            self.assertRaisesRegex(ValueError, "fixture stop during attachment"),
        ):
            adapter.call(resource, ("remote-preflight",), cwd=None, checkpoint=checkpoint)
        backend.run.assert_not_awaited()

    def test_command_error_strips_declared_credentials_and_origin_from_whole_stderr(self) -> None:
        model_key = "fixture-model-secret"
        adapter = _adapter(OPENAI_API_KEY=model_key)
        backend = OpenSandboxBackend(ref=WorkspaceRef(provider="opensandbox", id=RESOURCE))
        stderr = f"error for {MARKER}\nhttps://sandbox.example.invalid/v1: {model_key}\nend"
        with (
            patch.object(
                backend, "run", return_value=CommandResult(exit_code=2, stdout="", stderr=stderr)
            ),
            self.assertRaises(OpenSandboxCommandError) as caught,
        ):
            asyncio.run(adapter._call(backend, ("fixture", "private-argument"), 8))
        self.assertEqual(caught.exception.exit_code, 2)
        self.assertEqual(
            caught.exception.stderr, "error for [redacted]\n[redacted]/v1: [redacted]\nend"
        )
        self.assertEqual(str(caught.exception), "Remote command exited with code 2")

    def test_provider_raw_log_is_suppressed_only_inside_adapter_request(self) -> None:
        manager = AsyncMock()
        manager.__aenter__.return_value = manager
        logger = logging.getLogger("opensandbox.adapters.sandboxes_adapter")

        async def failed_request(*args: object) -> None:
            logger.warning(MARKER)
            raise SandboxApiException(status_code=500, message=MARKER)

        manager.list_sandbox_infos.side_effect = failed_request
        with (
            patch("factory.isolated_runs.opensandbox.SandboxManager.create", return_value=manager),
            self.assertNoLogs(logger),
            self.assertRaises(OpenSandboxUnavailable) as caught,
        ):
            _adapter().probe()
        self.assertNotIn(MARKER, str(caught.exception))
        with self.assertLogs(logger) as captured:
            logger.warning("external request")
        self.assertIn("external request", captured.output[0])


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "condition",
    [
        "source",
        "legacy",
        "standard-crlf",
        "buffered-views",
        "charset-utf-8",
        "charset-latin-1",
        "charset-conflict",
        "installed",
        "cancel-pre-ready",
        "cancel-page",
        "first-timeout",
        "idle-timeout",
        "loses-id",
        "still-alive",
        "missing-end",
        "malformed-after-end",
        "malformed-encoding",
        "malformed-newline",
        "zero-code-error",
        "malformed-unknown",
        "outer-limit",
        "error-limit",
        "redirect",
        "foreign-endpoint",
    ],
)
def test_follow_uses_pinned_sdk_stream_and_owned_command_retirement(
    condition: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "factory.isolated_runs.observation_transport"
    if condition == "first-timeout":
        monkeypatch.setattr(f"{module}.FIRST_FRAME_SECONDS", 0.1)
    if condition == "idle-timeout":
        monkeypatch.setattr(f"{module}.IDLE_SECONDS", 0.1)
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    identity = "fixture-observer-command"
    runtime = "a" * 64 if condition == "installed" else None
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture-project", run_id=RUN),
            resource_id=RESOURCE,
            start_attempt_id="b" * 32,
            generation=runtime,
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
            control=ObservationView(
                run_id=RUN,
                process="alive",
                journal="fixture",
                journal_status=JournalStatus(revision=1, status="active", nodes={}, answers={}),
            ),
            artifact_head=0,
        ),
    )
    page = PageFrame(
        kind="page",
        seq=2,
        payload=FactPage(
            start=0,
            head=1,
            facts=(
                LedgerFact(
                    source_id=ledger_source_id(RUN, 0),
                    kind="task_checkout_reserved",
                    data={"at": 1, "reason": "метка"},
                ),
            ),
        ),
    )
    end = EndFrame(kind="end", seq=3, payload=End(reason="lease", sent_until=1))
    if condition == "buffered-views":
        end = end.model_copy(update={"seq": 105})
    proxy = f"{LIFECYCLE}/proxy/44772/command"
    reached = asyncio.Event()
    finished = asyncio.Event()
    continue_response = asyncio.Event()
    still_running = True
    interrupted: list[str] = []
    identified: list[str] = []
    requests: list[tuple[str, str]] = []
    closed = False

    def event(kind: str, data: str = "") -> bytes:
        prefix = b"" if condition == "legacy" else b"data: "
        separator = b"\r\n\r\n" if condition == "standard-crlf" else b"\n\n"
        payload = json.dumps({"type": kind, "text": data, "timestamp": 1}, ensure_ascii=False)
        return prefix + payload.encode("utf-8") + separator

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal still_running
            if condition in {"charset-latin-1", "charset-conflict"}:
                pytest.fail("SDK received observation bytes with a conflicting charset")
            if condition == "error-limit":
                for _ in range(18):
                    yield b"e" * 4096
                pytest.fail("SDK read beyond the error body cap")
            if condition != "loses-id":
                yield event("init", identity)
            if condition in {"cancel-pre-ready", "first-timeout", "loses-id"}:
                reached.set()
                await continue_response.wait()
            if condition == "outer-limit":
                yield b'data: {"text":"'
                for _ in range(17):
                    yield b"x" * 4096
                pytest.fail("SDK read beyond the raw SSE event cap")
            if condition == "buffered-views":
                # View 103 starts in a later decoder slice of the same SDK message.
                # View 104's SSE event begins in that HTTP read and ends in the next.
                prefix = b"".join(encode_observation_frame(frame) for frame in (ready, view, page))
                prefix += b"".join(
                    encode_observation_frame(PulseFrame(kind="pulse", seq=i, payload=Pulse()))
                    for i in range(3, 103)
                )
                assert len(prefix) > OBSERVATION_CHUNK_BYTES
                first = prefix + encode_observation_frame(view.model_copy(update={"seq": 103}))
                second = encode_observation_frame(view.model_copy(update={"seq": 104}))
                block = event("stdout", first.decode()) + event("stdout", second.decode())
                yield block[:-4]
                yield block[-4:]
            else:
                block = b"".join(
                    event("stdout", encode_observation_frame(frame).decode())
                    for frame in (ready, view, page)
                )
                for offset in range(0, len(block), 101):
                    yield block[offset : offset + 101]
            reached.set()
            await continue_response.wait()
            if condition != "missing-end":
                yield event("stdout", encode_observation_frame(end).decode())
            still_running = condition == "malformed-unknown"
            if condition in {"malformed-after-end", "malformed-unknown"}:
                yield b"data: fictional-private-invalid-payload\n\n"
            if condition == "malformed-encoding":
                yield b"data: " + '{"type":"ping","timestamp":3}'.encode("utf-16-le") + b"\n\n"
            if condition == "malformed-newline":
                yield 'data: {"type":"ping","timestamp":3,"text":"\u0085"}\n\n'.encode()
            if condition == "zero-code-error":
                yield b'data: {"type":"error","timestamp":2,"error":{"exit_code":0}}\n\n'
            yield event("execution_complete")
            finished.set()

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def send(http: httpx.Request) -> httpx.Response:
        nonlocal still_running
        assert http.url.host == "sandbox.example.invalid"
        assert http.headers["OPEN-SANDBOX-API-KEY"] == MARKER
        assert http.headers["accept-encoding"] == "identity"
        key = http.method, http.url.path
        requests.append(key)
        if key == ("GET", LIFECYCLE):
            if condition == "redirect":
                return httpx.Response(302, headers={"location": "https://other.invalid/"})
            return httpx.Response(200, json=_lifecycle_json())
        if key[0] == "GET" and key[1].startswith(f"{LIFECYCLE}/endpoints/"):
            assert http.url.params["use_server_proxy"] == "true"
            endpoint = (
                "other.invalid" if condition == "foreign-endpoint" else "sandbox.example.invalid"
            )
            return httpx.Response(200, json={"endpoint": endpoint + proxy.removesuffix("/command")})
        if key == ("POST", proxy):
            body = json.loads(http.content)
            assert MARKER not in http.content.decode()
            assert body["cwd"] == WORKSPACE
            assert body["argv"][-4:] == ["observe", SCRATCH, *request.arguments()]
            assert body["argv"][0] == (
                "/opt/factory-runtime/bin/python" if runtime else ".factory/.venv/bin/python"
            )
            if runtime:
                assert body["argv"][-7:-4] == [runtime, "--detached-runtime", runtime]
            assert body["timeout"] == 6500 and "background" not in body
            charset = {
                "charset-utf-8": "; charset=UTF-8",
                "charset-latin-1": "; charset=latin-1",
                "charset-conflict": "; charset=utf-8; charset=latin-1",
            }.get(condition, "")
            return httpx.Response(
                500 if condition == "error-limit" else 200,
                headers={"content-type": f"text/event-stream{charset}"},
                stream=Body(),
            )
        if key == ("GET", f"{proxy}/status/{identity}"):
            return httpx.Response(
                200,
                json={
                    "id": identity,
                    "running": still_running,
                    "exit_code": None if still_running else 0,
                },
            )
        assert key == ("DELETE", proxy) and http.url.params["id"] == identity
        interrupted.append(identity)
        if condition not in {"still-alive", "malformed-unknown"}:
            still_running = False
        return httpx.Response(200)

    async def proof() -> None:
        async def record_execution(identifier: str) -> None:
            identified.append(identifier)

        execute = partial(
            adapter.follow_observation,
            resource,
            request,
            runtime=runtime,
            record_execution=record_execution,
        )
        async with observation_session(request, execute) as session:
            if condition in {"charset-latin-1", "charset-conflict"}:
                with pytest.raises(ObservationRetirementUnknown):
                    await session.receive()
                return
            if condition in {"redirect", "foreign-endpoint"}:
                with pytest.raises(ObservationError, match="binding"):
                    await session.receive()
                return
            if condition in {"outer-limit", "error-limit"}:
                expected = (
                    ObservationRetirementUnknown if condition == "error-limit" else ObservationError
                )
                with pytest.raises(
                    expected, match="interrupted" if condition == "error-limit" else "limit"
                ):
                    await session.receive()
                return
            if condition in {"cancel-pre-ready", "loses-id"}:
                await asyncio.wait_for(reached.wait(), timeout=2)
                return
            if condition == "first-timeout":
                with pytest.raises(ObservationError, match="interrupted"):
                    await session.receive()
                assert reached.is_set()
                return
            assert await session.receive() == ready
            assert identified == [identity]
            initial = await session.receive()
            assert isinstance(initial, ViewFrame) and initial == view
            assert await session.receive() == page
            if condition == "buffered-views":
                assert initial.received_at is not None
                for seq in range(3, 103):
                    assert await session.receive() == PulseFrame(
                        kind="pulse", seq=seq, payload=Pulse()
                    )
                for seq in (103, 104):
                    buffered = await session.receive()
                    assert isinstance(buffered, ViewFrame) and buffered.seq == seq
                    assert buffered.received_at == initial.received_at
            assert not finished.is_set()
            if condition in {"cancel-page", "still-alive"}:
                return
            if condition == "idle-timeout":
                with pytest.raises(ObservationError, match="interrupted"):
                    await session.receive()
                return
            continue_response.set()
            if condition == "missing-end":
                with pytest.raises(ObservationError, match="interrupted"):
                    await session.receive()
            else:
                assert await session.receive() == end
                if condition in {
                    "malformed-after-end",
                    "malformed-encoding",
                    "malformed-newline",
                    "zero-code-error",
                    "malformed-unknown",
                }:
                    message = "interrupted" if condition == "malformed-unknown" else "invalid"
                    with pytest.raises(ObservationError, match=f"^observation-{message}$"):
                        await session.receive()
                else:
                    assert await session.receive() is None

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send):
        if condition in {
            "loses-id",
            "still-alive",
            "error-limit",
            "malformed-unknown",
            "charset-latin-1",
            "charset-conflict",
        }:
            with pytest.raises(ObservationRetirementUnknown):
                asyncio.run(proof())
        else:
            asyncio.run(proof())
    if condition in {"redirect", "foreign-endpoint"}:
        assert ("POST", proxy) not in requests
    else:
        assert closed and requests.count(("POST", proxy)) == 1
    assert interrupted == (
        [identity]
        if condition
        in {
            "cancel-pre-ready",
            "cancel-page",
            "first-timeout",
            "idle-timeout",
            "still-alive",
            "outer-limit",
            "malformed-unknown",
        }
        else []
    )
    if condition in {"loses-id", "still-alive", "malformed-unknown"}:
        assert still_running
    assert identified == (
        []
        if condition
        in {
            "loses-id",
            "error-limit",
            "redirect",
            "foreign-endpoint",
            "charset-latin-1",
            "charset-conflict",
        }
        else [identity]
    )


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (503, {}),
        (200, {"content-encoding": "gzip"}),
        (200, {"content-length": "2049"}),
    ],
)
def test_collect_response_rejects_header_failure_before_sdk_can_read_body(
    status: int, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = False

    class Unreadable(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield pytest.fail("OpenSandbox read a refused collect response body")

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=Unreadable(), request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    async def check() -> None:
        async with _Transport(
            httpx.URL("https://fixture.invalid"), ssl.create_default_context()
        ) as transport:
            transport.collect_output = ("fixture", 2048)
            request = httpx.Request(
                "GET",
                "https://fixture.invalid/v1/sandboxes/fixture/proxy/44772/files/download",
                params={"path": "/factory-run/collect.bin"},
            )
            with pytest.raises(OpenSandboxPolicyError, match="response size or encoding"):
                await transport.handle_async_request(request)
            assert closed and transport.collect_reader_closed()
            wrong = httpx.Request(
                "GET",
                "https://fixture.invalid/v1/sandboxes/elsewhere/proxy/44772/files/download",
                params={"path": "/factory-run/collect.bin"},
            )
            with pytest.raises(OpenSandboxPolicyError, match="path or range changed"):
                await transport.handle_async_request(wrong)

    asyncio.run(check())


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("age", "remaining", "admission_left", "wait"),
    [(0, 1, 1, 0.5), (0.25, 1, 1, 0.25), (1, 1, 1, 0), (0, 0.25, 1, 0), (0, 1, 0.75, 0.25)],
)
def test_early_collect_loss_preserves_time_for_exact_exit_proof(
    age: float, remaining: float, admission_left: float, wait: float
) -> None:
    async def check() -> None:
        loop = asyncio.get_running_loop()
        transport = Mock(spec=_Transport, observation_sent=True)
        commands = AsyncMock()
        calls: list[str] = []
        now = loop.time()

        async def run(
            argv: list[str], *, opts: RunCommandOpts, handlers: ExecutionHandlers
        ) -> Execution:
            calls.append("submit")
            assert handlers.on_init is not None
            init = handlers.on_init(ExecutionInit(id="stat", timestamp=1))
            if isawaitable(init):
                await init
            clock.time.return_value = now + age
            transport.reap_deadline = now + age + admission_left
            raise OSError("lost command stream")

        async def status(execution: str) -> CommandStatus:
            assert execution == "stat"
            calls.append("status")
            assert clock.time() == pytest.approx(now + age + wait, rel=0, abs=1e-6)
            return CommandStatus(id=execution, running=False, exit_code=0)

        async def advance(delay: float) -> None:
            assert delay > 0
            calls.append("wait")
            clock.time.return_value += delay

        commands.run.side_effect = run
        commands.get_command_status.side_effect = status
        with (
            patch("factory.isolated_runs.opensandbox.asyncio", wraps=asyncio) as runtime,
            patch("factory.isolated_runs.opensandbox.time_left", return_value=remaining),
        ):
            clock = Mock(wraps=loop)
            clock.time.return_value = now
            runtime.get_running_loop.return_value = clock
            runtime.sleep = AsyncMock(side_effect=advance)
            with pytest.raises(OSError, match="lost command stream"):
                await _follow_command(
                    commands, ("fixture",), Mock(), transport, 8, None, collect=True
                )
            runtime.timeout_at.assert_called_once_with(now + age + min(remaining, admission_left))
        assert calls == ["submit", *(["wait"] if wait else []), "status"]
        commands.interrupt.assert_not_called()
        assert transport.observation_retired is True

    asyncio.run(check())


@pytest.mark.level("integration")
@pytest.mark.parametrize("cut", ["unsent", "headers", "init", "missing", "unproved"])
def test_collect_cancel_during_command_admission(cut: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    command = f"{LIFECYCLE}/proxy/44772/command"
    reached = asyncio.Event()
    resume = asyncio.Event()
    closed = asyncio.Event()
    requests: list[str] = []
    recorded = AsyncMock()
    output = Mock(spec=ReceiverOutput)
    output.command_seconds = 8.0

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if cut != "headers":
                reached.set()
                await resume.wait()
            yield (
                b'data: {"type":"init","text":"owned","timestamp":1}\n\n'
                b'data: {"type":"stdout","text":"late","timestamp":2}\n\n'
            )
            pytest.fail("Cancelled collect continued consuming the command")

        async def aclose(self) -> None:
            closed.set()

    async def send(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIFECYCLE:
            return httpx.Response(200, json=_lifecycle_json())
        if request.url.path.startswith(f"{LIFECYCLE}/endpoints/"):
            endpoint = "sandbox.example.invalid" + command.removesuffix("/command")
            return httpx.Response(200, json={"endpoint": endpoint})
        requests.append(request.method)
        if request.method == "POST":
            assert request.url.path == command
            assert json.loads(request.content)["argv"][-3:] == ["collect", SCRATCH, "{}"]
            if cut == "headers":
                reached.set()
                await resume.wait()
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Body())
        if request.method == "DELETE":
            assert request.url.path == command and request.url.params["id"] == "owned"
            return httpx.Response(200)
        assert request.url.path == f"{command}/status/owned" and closed.is_set()
        running = "DELETE" not in requests
        code = 137 if cut == "unproved" else SUPERVISED_CANCEL
        return httpx.Response(
            200, json={"id": "owned", "running": running, "exit_code": None if running else code}
        )

    handle = _Transport.handle_async_request

    async def preflight(transport: _Transport, request: httpx.Request) -> httpx.Response:
        if cut == "unsent" and request.method == "POST":
            reached.set()
            await resume.wait()
        return await handle(transport, request)

    async def check() -> None:
        task = asyncio.create_task(
            adapter.execute_collect(
                resource,
                "{}",
                output,
                runtime=None,
                deadline=time.monotonic() + 8,
                record_execution=recorded,
            )
        )
        await reached.wait()
        task.cancel()
        if cut != "missing":
            resume.set()
        if cut in {"missing", "unproved"}:
            with pytest.raises(ObservationRetirementUnknown):
                await task
            output.retired.assert_not_called()
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
            output.retired.assert_called_once()
        output.stdout.assert_not_called()
        if cut in {"unsent", "missing"}:
            recorded.assert_not_awaited()
            assert requests == ([] if cut == "unsent" else ["POST"])
        else:
            recorded.assert_awaited_once_with("owned")
            assert requests == ["POST", "GET", "DELETE", "GET"]
        assert closed.is_set() == (cut != "unsent")

    if cut == "missing":
        monkeypatch.setattr("factory.isolated_runs.opensandbox.REMOTE_REAP_SECONDS", 0.025)
    monkeypatch.setattr(_Transport, "handle_async_request", preflight)
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send):
        asyncio.run(asyncio.wait_for(check(), timeout=2))


@pytest.mark.level("integration")
@pytest.mark.parametrize("exit_code", [0, SUPERVISED_FAILURE, SUPERVISED_CANCEL, 137])
@pytest.mark.parametrize("interrupted", [False, True])
def test_live_observer_reopens_only_after_supervised_exit(
    request: pytest.FixtureRequest, exit_code: int, interrupted: bool
) -> None:
    from tests.factory.isolated_runs.test_registry import RegistryTests

    case = RegistryTests()
    case.setUp()
    request.addfinalizer(case.doCleanups)
    run, resource, source = case._started_sandbox(1)
    adapter = _adapter()
    sandbox = AsyncMock()
    transport = Mock(spec=_Transport)
    transport.observation_sent = True
    transport.observation_retired = False
    identity = "fixture-execution"

    async def submitted(
        argv: list[str], *, opts: RunCommandOpts, handlers: ExecutionHandlers
    ) -> Execution:
        assert argv[-4:-1] == ["observe", SCRATCH, "--follow"]
        assert handlers.on_init is not None
        event = handlers.on_init(ExecutionInit(id=identity, timestamp=1))
        if isawaitable(event):
            await event
        if interrupted:
            raise OSError("synthetic stream loss after admission")
        return Execution(id=identity, exit_code=exit_code)

    sandbox.commands.run.side_effect = submitted
    sandbox.commands.get_command_status.return_value = CommandStatus(
        id=identity, running=False, exit_code=exit_code
    )

    def open_reader(
        target: Resource, query: ObservationRequest, *, record_execution: RecordExecution
    ) -> AbstractAsyncContextManager[ObservationSession]:
        assert isinstance(target, SandboxResource)
        execute = partial(
            adapter.follow_observation,
            target,
            query,
            runtime=None,
            record_execution=record_execution,
        )
        return observation_session(query, execute)

    unknown = exit_code == 137
    with patch.object(adapter, "_scoped_receiver") as scoped:
        scoped.return_value.__aenter__.return_value = (sandbox, transport)
        with (
            pytest.raises(ObservationRetirementUnknown) if unknown else nullcontext(),
            ObservationSessions(open_reader, case.registry) as sessions,
        ):
            session = sessions.open(resource, source)
            assert session is not None
            (reader,) = session.futures()
            assert isinstance(reader.exception(timeout=3), ObservationError)
            pending = case.registry.get(run.id).observer_pending
            assert pending is not None and pending.execution_id == identity
        assert transport.observation_retired is not unknown
        if unknown:
            assert case.registry.get(run.id).observer_pending == pending
            with ObservationSessions(open_reader, case.registry) as successor:
                with pytest.raises(StaleCheckpoint):
                    successor.open(resource, source)
        else:
            assert case.registry.get(run.id).observer_pending is None
            replacement, _ = case.registry.reserve_observer(source)
            assert replacement.nonce != pending.nonce
        sandbox.commands.run.assert_awaited_once()
        sandbox.commands.get_command_status.assert_awaited_with(identity)


@pytest.mark.level("unit")
@pytest.mark.parametrize("exit_code", [SUPERVISED_FAILURE, 137])
@pytest.mark.parametrize("action", ["collect", "observe"])
def test_collect_requires_supervisor_exit_before_confirming_retirement(
    exit_code: int, action: str
) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)

    async def check() -> None:
        sandbox = AsyncMock()
        output = Mock(spec=ReceiverOutput)
        output.command_seconds = 8.0
        transport = Mock(spec=_Transport)
        transport.observation_sent = True
        transport.observation_retired = False
        transport.collect_reader_closed.return_value = True
        initialized = AsyncMock()

        async def submitted(
            argv: list[str], *, opts: RunCommandOpts, handlers: ExecutionHandlers
        ) -> Execution:
            assert opts.timeout == timedelta(seconds=8)
            expected = [action, SCRATCH]
            if action == "observe":
                expected.append("terminal")
            expected.append("{}")
            assert argv[-len(expected) :] == expected
            assert handlers.on_init is not None
            event = handlers.on_init(ExecutionInit(id="fixture-execution", timestamp=1))
            if isawaitable(event):
                await event
            return Execution(id="fixture-execution", exit_code=exit_code)

        sandbox.commands.run.side_effect = submitted
        sandbox.commands.get_command_status.return_value = CommandStatus(
            id="fixture-execution", running=False, exit_code=exit_code
        )

        async def execute() -> int:
            command = (
                adapter.execute_collect if action == "collect" else adapter.execute_terminal_observe
            )
            return await command(
                resource,
                "{}",
                output,
                runtime=None,
                deadline=time.monotonic() + 8,
                record_execution=initialized,
            )

        with patch.object(adapter, "_scoped_receiver") as attach:
            attach.return_value.__aenter__.return_value = (sandbox, transport)
            if exit_code == SUPERVISED_FAILURE:
                assert await execute() == exit_code
                output.retired.assert_called_once()
            else:
                with pytest.raises(ObservationRetirementUnknown):
                    await execute()
                output.retired.assert_not_called()
        initialized.assert_awaited_once_with("fixture-execution")

    asyncio.run(check())


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "step", ["read", "chunks", "body", "sdk", "produce", "short", "failed", "external"]
)
def test_reader_exit_during_file_teardown(step: str) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)

    async def check() -> None:
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=RUN), resource_id=RESOURCE
        )
        permit = ObserverReservation(source=source, nonce="a" * 32)
        session = Session(
            permit,
            Mock(spec=Registry),
            asyncio.get_running_loop(),
            time.monotonic,
            notify_frame=Event().set,
        )
        reached, release = asyncio.Event(), asyncio.Event()
        output = Mock(spec=ReceiverOutput)
        output.command_seconds = 1.0
        transport = Mock(spec=_Transport)
        transport.observation_retired = True
        transport.collect_reader_closed.return_value = True
        sdk = AsyncMock()

        async def gate() -> None:
            reached.set()
            await release.wait()

        class Raw(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"a"
                if step == "read":
                    await gate()
                if step != "short":
                    yield b"b"

            async def aclose(self) -> None:
                if step == "body":
                    await gate()

        body = _CollectBody(Raw(), closed=False)

        class Chunks:
            def __aiter__(self) -> AsyncIterator[bytes]:
                return body.__aiter__()

            async def aclose(self) -> None:
                if step == "chunks":
                    await gate()
                await body.aclose()

        async def close_sdk(*_args: object) -> bool:
            if step in {"sdk", "produce", "short", "failed", "external"}:
                await gate()
            if step == "failed":
                raise TimeoutError
            return False

        sdk.__aexit__.side_effect = close_sdk
        sdk.__aenter__.return_value.files.read_bytes_stream.return_value = Chunks()

        @asynccontextmanager
        async def attach(
            _resource: SandboxResource, deadline: float
        ) -> AsyncIterator[tuple[object, _Transport]]:
            with probe_deadline(deadline):
                async with _sdk_context(sdk) as client:
                    yield client, transport

        async def transfer() -> None:
            deadline = time.monotonic() + 1
            if step == "produce":
                await adapter.execute_collect(
                    resource, "{}", output, runtime=None, deadline=deadline, record_execution=None
                )
            await adapter.download_collect(
                resource,
                io.BytesIO(),
                2,
                output,
                installed=False,
                deadline=deadline,
                record_execution=None,
            )
            pytest.fail("The cancelled file operation must not hand off a result")

        with (
            patch.object(adapter, "_scoped_receiver", side_effect=attach),
            patch("factory.isolated_runs.opensandbox._follow_command", return_value=0) as command,
        ):
            session.start_file(transfer)
            assert session._file is not None
            await reached.wait()
            await session._finish_reader(clean=True)
            assert not session.retired()
            if step == "external":
                assert session._file_task is not None
                session._file_task.cancel()
            release.set()
            pending = asyncio.wrap_future(session._file)
            if step in {"failed", "external"}:
                with pytest.raises(ObservationRetirementUnknown):
                    await pending
                with pytest.raises(ObservationRetirementUnknown):
                    session.retired()
                output.retired.assert_not_called()
                return
            if step == "short":
                with pytest.raises(ObservationError, match="invalid"):
                    await pending
                assert session.delivery_outcome() == "invalid"
            else:
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert session.delivery_outcome() == "neutral"
            assert session.retired()
            assert step == "produce" or body.closed
            command.assert_awaited_once()
            output.retired.assert_called_once()
            with pytest.raises(StaleCheckpoint), session.guard():
                pytest.fail("late write")

    asyncio.run(asyncio.wait_for(check(), timeout=2))


@pytest.mark.level("integration")
@pytest.mark.parametrize("cut", ["unsent", "headers", "stalled", "external", "failed"])
def test_reader_eof_during_collect_get(cut: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)
    proxy = f"{LIFECYCLE}/proxy/44772"
    reached, resume, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    output = Mock(spec=ReceiverOutput)
    output.command_seconds = 8.0
    target = io.BytesIO()
    requests: list[str] = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield pytest.fail("Cancelled download consumed the body")

        async def aclose(self) -> None:
            if cut == "failed":
                raise TimeoutError
            closed.set()

    async def send(request: httpx.Request) -> httpx.Response:
        if request.url.path == LIFECYCLE:
            return httpx.Response(200, json=_lifecycle_json())
        if request.url.path.startswith(f"{LIFECYCLE}/endpoints/"):
            return httpx.Response(200, json={"endpoint": f"sandbox.example.invalid{proxy}"})
        requests.append(request.url.path)
        if request.method == "POST":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=(
                    'data: {"type":"init","text":"stat","timestamp":1}\n\n'
                    'data: {"type":"execution_complete","timestamp":2}\n\n'
                ),
            )
        if request.url.path == f"{proxy}/command/status/stat":
            return httpx.Response(200, json={"id": "stat", "running": False, "exit_code": 0})
        assert request.url.path == f"{proxy}/files/download"
        reached.set()
        await resume.wait()
        return httpx.Response(200, stream=Body())

    handle = _Transport.handle_async_request

    async def before_send(transport: _Transport, request: httpx.Request) -> httpx.Response:
        if cut == "unsent" and request.url.path == f"{proxy}/files/download":
            reached.set()
            await resume.wait()
        return await handle(transport, request)

    async def check() -> None:
        source = FactSource(
            address=RunAddress(factory_id="fixture", run_id=RUN), resource_id=RESOURCE
        )
        permit = ObserverReservation(source=source, nonce="a" * 32)
        session = Session(
            permit,
            Mock(spec=Registry),
            asyncio.get_running_loop(),
            time.monotonic,
            notify_frame=Event().set,
        )

        async def transfer() -> None:
            await adapter.download_collect(
                resource,
                target,
                2,
                output,
                installed=False,
                deadline=time.monotonic() + 8,
                record_execution=None,
            )
            pytest.fail("Cancelled download handed off a file")

        session.start_file(transfer)
        await reached.wait()
        assert session._file is not None and session._file_task is not None
        await session._finish_reader(clean=True)
        assert not session.retired()
        if cut == "external":
            session._file_task.cancel()
        if cut != "stalled":
            resume.set()
        pending = asyncio.wrap_future(session._file)
        if cut in {"stalled", "external", "failed"}:
            with pytest.raises(ObservationRetirementUnknown):
                await pending
            with pytest.raises(ObservationRetirementUnknown):
                session.retired()
            output.retired.assert_not_called()
        else:
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert session.retired()
            assert session.delivery_outcome() == "neutral"
            output.retired.assert_called_once()
        assert closed.is_set() == (cut == "headers")
        assert requests == [f"{proxy}/command", f"{proxy}/command/status/stat"] + (
            [] if cut == "unsent" else [f"{proxy}/files/download"]
        )
        assert not target.getvalue()

    monkeypatch.setattr(_Transport, "handle_async_request", before_send)
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send):
        asyncio.run(asyncio.wait_for(check(), timeout=3))


@pytest.mark.level("integration")
def test_collect_file_stream_stops_at_exact_size_and_closes_after_cancellation() -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)

    async def check() -> None:
        ready = asyncio.Event()
        closed = asyncio.Event()
        sandbox = AsyncMock()
        files = sandbox.files

        async def chunks(parts: tuple[bytes, ...], *, stall: bool = False) -> AsyncIterator[bytes]:
            try:
                for part in parts:
                    yield part
                if stall:
                    ready.set()
                    await asyncio.Event().wait()
            finally:
                closed.set()

        class BrokenClose:
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"abc"

            async def aclose(self) -> None:
                raise TimeoutError("fixture reader close")

        request = files.read_bytes_stream
        request.side_effect = [
            chunks((b"abc", b"def")),
            chunks((b"abc",)),
            chunks((b"abc", b"def", b"!")),
            chunks((b"abc",), stall=True),
            BrokenClose(),
            SandboxError("fixture acquisition failed after headers"),
            chunks((b"abc",)),
        ]
        output = Mock(spec=ReceiverOutput)
        output.command_seconds = 8.0

        async def download(target: io.BytesIO) -> None:
            await adapter.download_collect(
                resource,
                target,
                6,
                output,
                installed=False,
                deadline=time.monotonic() + 8,
                record_execution=None,
            )

        with (
            patch.object(adapter, "_scoped_receiver") as attached,
            patch("factory.isolated_runs.opensandbox._follow_command", return_value=0),
        ):
            transport = Mock(spec=_Transport)
            transport.observation_retired = True
            transport.collect_reader_closed.return_value = True
            attached.return_value.__aenter__.return_value = (sandbox, transport)
            exact = io.BytesIO()
            await download(exact)
            assert exact.getvalue() == b"abcdef"
            short = io.BytesIO()
            with pytest.raises(OpenSandboxPolicyError, match="incomplete"):
                await download(short)
            assert short.getvalue() == b"abc"
            excess = io.BytesIO()
            with pytest.raises(OpenSandboxPolicyError, match="exceeds its size"):
                await download(excess)
            assert excess.getvalue() == b"abcdef"
            stalled = io.BytesIO()
            closed.clear()
            task = asyncio.create_task(download(stalled))
            await asyncio.wait_for(ready.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed.is_set() and stalled.getvalue() == b"abc"
            assert output.retired.call_count == 4
            with pytest.raises(ObservationRetirementUnknown):
                await download(io.BytesIO())
            assert output.retired.call_count == 4
            transport.collect_reader_closed.return_value = False
            with pytest.raises(ObservationRetirementUnknown):
                await download(io.BytesIO())
            assert output.retired.call_count == 4
            transport.collect_reader_closed.return_value = True
            attached.return_value.__aexit__.side_effect = TimeoutError("fixture blocked close")
            with pytest.raises(ObservationRetirementUnknown):
                await download(io.BytesIO())
            assert output.retired.call_count == 4
        for call in request.await_args_list:
            assert call.args == ("/factory-run/collect.bin",)
            assert call.kwargs == {"chunk_size": 32 * 1024}

    asyncio.run(check())


@pytest.mark.level("integration")
def test_collect_timeout_bounds_the_sdk_inner_reader_close(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter()
    resource = adapter._resource(_info(), RUN, RESOURCE)

    async def check() -> None:
        reading = asyncio.Event()
        closing = asyncio.Event()

        class StalledRaw(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                reading.set()
                await asyncio.Event().wait()
                yield b"unreachable"

            async def aclose(self) -> None:
                closing.set()
                await asyncio.Event().wait()

        async def send(
            _transport: httpx.AsyncHTTPTransport, request: httpx.Request
        ) -> httpx.Response:
            return httpx.Response(200, stream=StalledRaw(), request=request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
        output = Mock(spec=ReceiverOutput)
        output.command_seconds = 8.0
        sandbox = AsyncMock()

        async with _Transport(
            httpx.URL("https://fixture.invalid"), ssl.create_default_context()
        ) as transport:
            transport.observation_resource = resource.id
            transport.observation_retired = True

            @asynccontextmanager
            async def scope(
                _resource: SandboxResource, deadline: float
            ) -> AsyncIterator[tuple[object, _Transport]]:
                with probe_deadline(deadline):
                    yield sandbox, transport

            async def sdk_read(path: str, *, chunk_size: int) -> object:
                request = httpx.Request(
                    "GET",
                    f"https://fixture.invalid/v1/sandboxes/{resource.id}/proxy/44772/files/download",
                    params={"path": path},
                )
                response = await transport.handle_async_request(request)
                return iter_async_response_bytes(response, chunk_size)

            sandbox.files.read_bytes_stream.side_effect = sdk_read
            with (
                patch.object(adapter, "_scoped_receiver", side_effect=scope),
                patch("factory.isolated_runs.opensandbox._follow_command", return_value=0),
                pytest.raises(ObservationRetirementUnknown),
            ):
                async with asyncio.timeout(0.025):
                    await adapter.download_collect(
                        resource,
                        io.BytesIO(),
                        6,
                        output,
                        installed=False,
                        deadline=time.monotonic() + 0.1,
                        record_execution=None,
                    )
            assert reading.is_set() and closing.is_set()
            assert not transport.collect_reader_closed()
            output.retired.assert_not_called()

    asyncio.run(asyncio.wait_for(check(), 2))


@pytest.mark.level("integration")
@pytest.mark.parametrize("status", [200, 503])
def test_collect_stat_uses_bounded_command_responses_before_file_access(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Oversized(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if status == 200:
                yield b'data: {"type":"stdout","text":"'
            for _ in range(20):
                yield b"x" * 4096
            pytest.fail("The stat response escaped its command limit")

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-type": "text/event-stream"},
            stream=Oversized(),
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    async def check() -> None:
        async with _Transport(
            httpx.URL("https://fixture.invalid"), ssl.create_default_context()
        ) as transport:
            transport.observation_resource = "fixture"
            request = httpx.Request(
                "POST", "https://fixture.invalid/v1/sandboxes/fixture/proxy/44772/command"
            )
            response = await transport.handle_async_request(request)
            with pytest.raises(ObservationError, match="limit"):
                await response.aread()
            await response.aclose()
            assert not transport.observation_retired and transport.collect_output is None
            read = httpx.Request(
                "GET",
                "https://fixture.invalid/v1/sandboxes/fixture/proxy/44772/files/download",
                params={"path": "/factory-run/collect.bin"},
            )
            with pytest.raises(ObservationError, match="binding"):
                await transport.handle_async_request(read)

    asyncio.run(check())
