"""Check OpenSandbox control-plane identity and trust before data-plane operations."""

import asyncio
import json
import logging
import ssl
import time
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxError
from opensandbox.models.execd import Execution, ExecutionLogs, OutputMessage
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

from factory.isolated_runs.binding import Binding
from factory.isolated_runs.docker import SCRATCH, WORKSPACE
from factory.isolated_runs.observer import ObserverWorkspaceUnavailable, observer_command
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
)
from factory.isolated_runs.probe_deadline import probe_deadline

RUN = "run-0123456789ab"
RESOURCE = "sandbox-test-resource"
MARKER = "fixture-control-key"
IMAGE = "example.invalid/factory@sha256:" + "a" * 64
LIFECYCLE = f"/v1/sandboxes/{RESOURCE}"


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
            for file in ("model-env.json", "codex-home/auth.json", "receiver.stderr"):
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
