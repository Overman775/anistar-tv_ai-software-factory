"""Manage only the current project's resources on one pinned OpenSandbox origin."""

import asyncio
import hashlib
import logging
import os
import re
import ssl
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from datetime import timedelta
from functools import partial
from io import IOBase
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from opensandbox import Sandbox, SandboxManager
from opensandbox.api.lifecycle import Client as LifecycleClient
from opensandbox.api.lifecycle.api.sandboxes import get_sandbox_network_policy
from opensandbox.api.lifecycle.models import PolicyStatusResponse
from opensandbox.api.lifecycle.types import Unset
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxException
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.sandboxes import NetworkPolicy, NetworkRule, SandboxFilter, SandboxInfo
from pydantic import ValidationError
from pydantic_ai.workspaces import WorkspaceError, WorkspaceRef
from pydantic_ai_harness.opensandbox_sandbox import OpenSandboxBackend

from factory.environment import settings
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.docker import OWNER_LABEL, RUN_LABEL, SCRATCH, WORKSPACE
from factory.isolated_runs.observer import check_observer_output, observer_command
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxAccessError,
    OpenSandboxCommandError,
    OpenSandboxCreateCleaned,
    OpenSandboxCreateRejected,
    OpenSandboxCreateUnknown,
    OpenSandboxCreateUnsent,
    OpenSandboxError,
    OpenSandboxOwnershipError,
    OpenSandboxPolicyError,
    OpenSandboxUnavailable,
    SandboxResource,
)
from factory.isolated_runs.opensandbox_transfer import install_base
from factory.isolated_runs.probe_deadline import probe_deadline, time_left

__all__ = [
    "OpenSandboxAccessError",
    "OpenSandboxAdapter",
    "OpenSandboxCommandError",
    "OpenSandboxCreateCleaned",
    "OpenSandboxCreateRejected",
    "OpenSandboxCreateUnknown",
    "OpenSandboxCreateUnsent",
    "OpenSandboxError",
    "OpenSandboxOwnershipError",
    "OpenSandboxPolicyError",
    "OpenSandboxUnavailable",
    "SandboxResource",
]

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
_RUN_ID = re.compile(r"run-[a-f0-9]{12}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_CREDENTIAL_NAME = re.compile(r"[A-Z][A-Z0-9_]*_(?:API_KEY|TOKEN)")
_CONTROL_PREFIXES = (
    "OPEN_SANDBOX_",
    "OPENSANDBOX_",
    "GH_",
    "GITHUB_",
    "GIT_",
    "GITLAB_",
    "GLAB_",
    "SSH_",
)
_ABSENT = {"DOCKER::SANDBOX_NOT_FOUND", "KUBERNETES::SANDBOX_NOT_FOUND", "FSB::SANDBOX_NOT_FOUND"}
_REJECTED = {
    "SANDBOX::INVALID_PARAMETER",
    "SANDBOX::INVALID_METADATA_LABEL",
    "DOCKER::INVALID_ENTRYPOINT",
}
_ARCHIVE_OUTPUTS = {"journal.sqlite3", "review.sqlite3", "receiver.log"}
_ARCHIVE_BUNDLE = re.compile(r"overfactory-git\.[A-Za-z0-9]{10}/result\.bundle")
_CONTROL_READS = {"start-receipt.json", "answer.json", "transport-probe.txt"}
_LEASE_REQUEST = re.compile(r"leases/[a-f0-9]{32}\.request")
_STATES = {
    "pending",
    "running",
    "pausing",
    "paused",
    "resuming",
    "stopping",
    "terminated",
    "failed",
    "succeeded",
}
_SDK_LOG_PREFIXES = ("opensandbox", "pydantic_ai_harness.opensandbox_sandbox", "httpx", "httpcore")
_SDK_REQUEST = ContextVar("factory_opensandbox_sdk_request", default=False)


class _SDKLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _SDK_REQUEST.get()


_SDK_LOG_FILTER = _SDKLogFilter()


class _Redirect(ValueError):
    pass


async def _close[T](close: Callable[[], Awaitable[T]]) -> T:
    try:
        remaining = time_left()
    except TimeoutError:
        # Cancellation of the request may already be unwinding. Bound cleanup independently.
        remaining = 0
    async with asyncio.timeout(remaining):
        return await close()


@asynccontextmanager
async def _sdk_context[T](manager: AbstractAsyncContextManager[T]) -> AsyncIterator[T]:
    stack = AsyncExitStack()
    client = await stack.enter_async_context(manager)
    try:
        yield client
    except BaseException:
        if not await _close(partial(stack.__aexit__, *sys.exc_info())):
            raise
    else:
        await _close(stack.aclose)


class _Transport(httpx.AsyncHTTPTransport):
    """Use one trust configuration and reject the SDK's cross-origin endpoint URLs."""

    def __init__(self, origin: httpx.URL, tls: ssl.SSLContext):
        super().__init__(verify=tls, trust_env=False, retries=0)
        self.origin = origin
        self.create_status: int | None = None
        self.create_unsent = False
        self.cleaned_id: str | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (request.url.scheme, request.url.host, request.url.port) != (
            self.origin.scheme,
            self.origin.host,
            self.origin.port,
        ):
            raise _Redirect("OpenSandbox endpoint differs from the pinned origin")
        create = request.method == "POST" and request.url.path == "/v1/sandboxes"
        try:
            # A shielded SDK cancellation can try a cleanup request after the deadline.
            async with asyncio.timeout(time_left()):
                response = await super().handle_async_request(request)
        except httpx.ConnectError, httpx.ConnectTimeout:
            if create:
                self.create_unsent = True
            raise
        if create:
            self.create_status = response.status_code
        if (
            request.method == "DELETE"
            and response.status_code == 204
            and self.create_status is not None
            and 200 <= self.create_status < 300
        ):
            sandbox_id = request.url.path.removeprefix("/v1/sandboxes/")
            if _ID.fullmatch(sandbox_id):
                self.cleaned_id = sandbox_id
        return response


def _access(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (ssl.SSLError, _Redirect)) or (
            isinstance(current, SandboxApiException) and current.status_code in {401, 403}
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _failure(error: BaseException) -> OpenSandboxError:
    if _access(error):
        return OpenSandboxAccessError("OpenSandbox refused the pinned authorization, TLS or origin")
    return OpenSandboxUnavailable("OpenSandbox did not confirm the requested operation")


def _remote_path(path: str) -> str:
    parsed = PurePosixPath(path)
    if (
        str(parsed) != path
        or not parsed.is_absolute()
        or ".." in parsed.parts
        or not (parsed.is_relative_to(SCRATCH) or parsed.is_relative_to(WORKSPACE))
        or parsed in {PurePosixPath(SCRATCH), PurePosixPath(WORKSPACE)}
    ):
        raise OpenSandboxPolicyError("Remote file path must be inside the run or work directory")
    return path


def _file_check(path: str) -> tuple[str, ...]:
    return ("sh", "-ec", 'test -f "$1" && test "$(realpath -e -- "$1")" = "$1"', "sh", path)


class OpenSandboxAdapter:
    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        tls: ssl.SSLContext,
        project_id: str,
        credential_names: tuple[str, ...] = (),
        control_key_env: str | None = None,
        credential_environment: Mapping[str, str] | None = None,
        egress_targets: tuple[str, ...] = (),
    ):
        target = urlsplit(endpoint)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.password is not None
            or target.path not in {"", "/"}
            or target.query
            or target.fragment
            or not tls.check_hostname
            or tls.verify_mode != ssl.CERT_REQUIRED
            or not api_key
        ):
            raise OpenSandboxAccessError("OpenSandbox requires a pinned HTTPS origin and key")
        if not _ID.fullmatch(project_id):
            raise OpenSandboxOwnershipError("Invalid OpenSandbox project identity")
        self._origin = httpx.URL(endpoint)
        self._api_key = api_key
        self._tls = tls
        self.project_id = project_id
        self._credential_names = credential_names
        self._control_key_env = control_key_env
        self._credential_environment = credential_environment
        self._egress_policy = NetworkPolicy(
            defaultAction="deny",
            egress=[NetworkRule(action="allow", target=x) for x in egress_targets],
        )

    def _connection(self, transport: _Transport, *, timeout: float = 8) -> ConnectionConfig:
        remaining = time_left(timeout)
        assert remaining is not None
        return ConnectionConfig(
            api_key=self._api_key,
            domain=str(self._origin).rstrip("/"),
            protocol="https",
            request_timeout=timedelta(seconds=remaining),
            follow_redirects=False,
            use_server_proxy=True,
            transport=transport,
            disable_metrics=True,
        )

    def _transport(self) -> _Transport:
        return _Transport(self._origin, self._tls)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[_Transport]:
        # The SDK logs upstream text before translating errors. Only its records from this
        # request are suppressed, including across concurrent operations on different hosts.
        for name in logging.Logger.manager.loggerDict.copy():
            if any(name == prefix or name.startswith(prefix + ".") for prefix in _SDK_LOG_PREFIXES):
                logging.getLogger(name).addFilter(_SDK_LOG_FILTER)
        token = _SDK_REQUEST.set(True)
        try:
            async with _sdk_context(self._transport()) as transport:
                yield transport
        finally:
            _SDK_REQUEST.reset(token)

    def _labels(self, run_id: str) -> dict[str, str]:
        if not _RUN_ID.fullmatch(run_id):
            raise OpenSandboxOwnershipError("Invalid OpenSandbox run identity")
        return {OWNER_LABEL: self.project_id, RUN_LABEL: run_id}

    def _resource(self, info: SandboxInfo, run_id: str, resource_id: str) -> SandboxResource:
        labels = info.metadata or {}
        if (
            not _ID.fullmatch(resource_id)
            or info.id != resource_id
            or any(labels.get(name) != value for name, value in self._labels(run_id).items())
        ):
            raise OpenSandboxOwnershipError("OpenSandbox resource identity or ownership changed")
        image = info.image.image if info.image is not None else ""
        _, _, digest = image.partition("@")
        platform = info.platform
        state = info.status.state.lower()
        return SandboxResource(
            id=resource_id,
            run_id=run_id,
            image=image,
            image_id=digest if _DIGEST.fullmatch(digest) else None,
            platform=f"{platform.os}/{platform.arch}" if platform else None,
            status=state if state in _STATES else "unknown",
            expires_at=info.expires_at,
        )

    async def _get(
        self, manager: SandboxManager, run_id: str, resource_id: str
    ) -> SandboxResource | None:
        if not _ID.fullmatch(resource_id):
            raise OpenSandboxOwnershipError("Invalid OpenSandbox resource ID")
        try:
            info = await manager.get_sandbox_info(resource_id)
        except SandboxApiException as exc:
            if exc.status_code == 404 and exc.error.code in _ABSENT:
                return None
            raise
        return self._resource(info, run_id, resource_id)

    @asynccontextmanager
    async def _manager(self) -> AsyncIterator[SandboxManager]:
        try:
            async with self._session() as transport:
                async with _sdk_context(
                    await SandboxManager.create(self._connection(transport))
                ) as manager:
                    yield manager
        except (SandboxException, httpx.HTTPError) as exc:
            time_left()
            raise _failure(exc) from None

    def probe(self) -> None:
        async def probe() -> None:
            async with self._manager() as manager:
                await manager.list_sandbox_infos(SandboxFilter(page=1, page_size=1))

        asyncio.run(probe())

    def find(self, run_id: str) -> tuple[SandboxResource, ...]:
        return self._list(self._labels(run_id))

    def list_project(self) -> tuple[SandboxResource, ...]:
        return self._list({OWNER_LABEL: self.project_id})

    def _list(self, labels: dict[str, str]) -> tuple[SandboxResource, ...]:
        async def find() -> tuple[SandboxResource, ...]:
            async with self._manager() as manager:
                page = 1
                found: dict[str, SandboxResource] = {}
                while True:
                    response = await manager.list_sandbox_infos(
                        SandboxFilter(metadata=labels, page=page, page_size=100)
                    )
                    if response.pagination.page != page:
                        raise OpenSandboxUnavailable("OpenSandbox did not confirm the listing page")
                    for info in response.sandbox_infos:
                        run_id = labels.get(RUN_LABEL) or (info.metadata or {}).get(RUN_LABEL, "")
                        found[info.id] = self._resource(info, run_id, info.id)
                    if not response.pagination.has_next_page:
                        return tuple(found.values())
                    page += 1

        return asyncio.run(find())

    def inspect(self, run_id: str, resource_id: str) -> SandboxResource | None:
        async def inspect() -> SandboxResource | None:
            async with asyncio.timeout(time_left()), self._manager() as manager:
                resource = await self._get(manager, run_id, resource_id)
            time_left()
            return resource

        return asyncio.run(inspect())

    def create(self, run_id: str, image: str) -> SandboxResource:
        return asyncio.run(self._create(run_id, image))

    async def _create(self, run_id: str, image: str) -> SandboxResource:
        labels = self._labels(run_id)
        if not image.strip():
            raise OpenSandboxCreateRejected("OpenSandbox requires an image reference")
        async with self._session() as transport:
            connection = self._connection(transport, timeout=30)
            try:
                sandbox = await Sandbox.create(
                    image,
                    timeout=None,
                    metadata=labels,
                    network_policy=self._egress_policy,
                    connection_config=connection,
                )
            except (SandboxException, httpx.HTTPError) as exc:
                if transport.cleaned_id is not None and await self._confirmed_cleaned(
                    connection, run_id, transport.cleaned_id
                ):
                    raise OpenSandboxCreateCleaned(
                        "OpenSandbox could not initialize the resource and confirmed its cleanup"
                    ) from None
                raise self._create_error(exc, transport) from None
            async with sandbox:
                try:
                    async with await SandboxManager.create(connection) as manager:
                        resource = await self._get(manager, run_id, sandbox.id)
                except SandboxException, httpx.HTTPError:
                    raise OpenSandboxCreateUnknown(
                        "OpenSandbox did not confirm the created resource"
                    ) from None
                if resource is None:
                    raise OpenSandboxCreateUnknown(
                        "OpenSandbox did not confirm the created resource"
                    )
                if resource.image != image:
                    raise OpenSandboxOwnershipError(
                        "OpenSandbox confirmed a different image reference"
                    )
                return resource

    async def _confirmed_cleaned(
        self, connection: ConnectionConfig, run_id: str, resource_id: str
    ) -> bool:
        try:
            async with await SandboxManager.create(connection) as manager:
                return await self._get(manager, run_id, resource_id) is None
        except SandboxException, httpx.HTTPError:
            return False

    def _create_error(
        self, exc: SandboxException | httpx.HTTPError, transport: _Transport
    ) -> OpenSandboxError:
        status = transport.create_status
        if (transport.create_unsent or status in {401, 403}) and _access(exc):
            return _failure(exc)
        if transport.create_unsent:
            return OpenSandboxCreateUnsent("OpenSandbox connection failed before create was sent")
        if isinstance(exc, SandboxApiException) and status == exc.status_code:
            if status in {400, 422} and exc.error.code in _REJECTED:
                return OpenSandboxCreateRejected(
                    "OpenSandbox refused the required sandbox configuration"
                )
            if status == 500 and exc.error.code == "DOCKER::SANDBOX_IMAGE_PULL_FAILED":
                return OpenSandboxCreateRejected("OpenSandbox could not pull the required image")
            if status == 429 and exc.error.code == "SANDBOX::POOL_CAPACITY_EXHAUSTED":
                return OpenSandboxCreateRejected(
                    "OpenSandbox reported temporary capacity exhaustion", temporary=True
                )
        return OpenSandboxCreateUnknown("OpenSandbox create outcome needs reconciliation")

    async def _checked(self, manager: SandboxManager, resource: SandboxResource) -> SandboxResource:
        current = await self._get(manager, resource.run_id, resource.id)
        if current is None:
            raise OpenSandboxUnavailable("Previously confirmed OpenSandbox resource is unavailable")
        if (current.image, current.image_id, current.platform) != (
            resource.image,
            resource.image_id,
            resource.platform,
        ):
            raise OpenSandboxOwnershipError(
                "OpenSandbox image or platform differs from its receipt"
            )
        return current

    def remove(self, resource: SandboxResource) -> None:
        async def remove() -> None:
            async with self._manager() as manager:
                await self._checked(manager, resource)
                await manager.kill_sandbox(resource.id)

        asyncio.run(remove())

    async def _running(self, connection: ConnectionConfig, resource: SandboxResource) -> None:
        async with _sdk_context(await SandboxManager.create(connection)) as manager:
            current = await self._checked(manager, resource)
        if current.expires_at is not None:
            raise OpenSandboxPolicyError("OpenSandbox imposed an automatic deletion deadline")
        if current.status != "running":
            raise OpenSandboxUnavailable("OpenSandbox resource is not running")

    @asynccontextmanager
    async def _attached(
        self, resource: SandboxResource, *, timeout: float = 8
    ) -> AsyncIterator[OpenSandboxBackend]:
        try:
            async with self._session() as transport:
                connection = self._connection(transport, timeout=timeout)
                await self._running(connection, resource)
                backend = OpenSandboxBackend(
                    ref=WorkspaceRef(provider="opensandbox", id=resource.id),
                    connection=connection,
                    working_dir=None,
                )
                try:
                    yield backend
                finally:
                    await _close(backend.aclose)
        except (SandboxException, WorkspaceError, httpx.HTTPError) as exc:
            time_left()
            raise _failure(exc) from None

    async def _call(
        self, backend: OpenSandboxBackend, argv: tuple[str, ...], timeout: float
    ) -> str:
        result = await backend.run(list(argv), timeout=time_left(timeout))
        if result.exit_code != 0:
            raise OpenSandboxCommandError(result.exit_code, self._redact(result.stderr))
        return result.stdout

    def _redact(self, data: str) -> str:
        environment = self._credential_environment
        if environment is None:
            environment = settings()
        markers = {
            self._api_key,
            str(self._origin).rstrip("/"),
            self._origin.host,
            *(environment.get(name) or "" for name in self._credential_names),
        }
        markers.discard("")
        replacement = "[redacted]"
        if any(marker in replacement for marker in markers):
            replacement = ""
        pattern = "|".join(re.escape(value) for value in sorted(markers, key=len, reverse=True))
        return re.sub(pattern, replacement, data)

    def call(
        self,
        resource: SandboxResource,
        argv: tuple[str, ...],
        *,
        cwd: str | None = WORKSPACE,
        timeout: float = 8,
        checkpoint: Callable[[], None] | None = None,
    ) -> str:
        if cwd not in {None, "/", WORKSPACE}:
            _remote_path(cwd)
        command = ("sh", "-ec", 'cd "$1"; shift; exec "$@"', "sh", cwd, *argv) if cwd else argv

        async def call() -> str:
            remaining = time_left()
            async with (
                asyncio.timeout(remaining),
                self._attached(resource, timeout=timeout) as backend,
            ):
                if remaining is not None or checkpoint is not None:
                    # Attachment can make requests before Harness starts the command.
                    await backend.get_sandbox()
                if checkpoint is not None:
                    checkpoint()
                output = await self._call(backend, command, timeout)
            time_left()
            return output

        return asyncio.run(call())

    def observe(self, resource: SandboxResource) -> str:
        command = observer_command(WORKSPACE, SCRATCH)

        async def observe() -> str:
            try:
                async with asyncio.timeout(time_left()), self._session() as transport:
                    connection = self._connection(transport)
                    await self._running(connection, resource)
                    remaining = time_left(8)
                    assert remaining is not None
                    client = await Sandbox.connect(
                        resource.id,
                        connection_config=connection,
                        connect_timeout=timedelta(seconds=remaining),
                        skip_health_check=True,
                    )
                    async with _sdk_context(client) as sandbox:
                        remaining = time_left(8)
                        assert remaining is not None
                        result = await sandbox.commands.run(
                            list(command),
                            opts=RunCommandOpts(
                                working_directory="/", timeout=timedelta(seconds=remaining)
                            ),
                        )
                time_left()
            except (SandboxException, httpx.HTTPError) as exc:
                time_left()
                raise _failure(exc) from None

            if result.exit_code is None:
                raise OpenSandboxUnavailable("OpenSandbox did not confirm observer completion")
            if result.exit_code != 0:
                stderr = "".join(message.text for message in result.logs.stderr)
                raise OpenSandboxCommandError(result.exit_code, self._redact(stderr))
            stdout = "".join(message.text for message in result.logs.stdout)
            return check_observer_output(stdout)

        return asyncio.run(observe())

    def verify_egress(self, resource: SandboxResource) -> None:
        if resource.expires_at is not None:
            raise OpenSandboxPolicyError("OpenSandbox imposed an automatic deletion deadline")

        async def verify() -> None:
            async with asyncio.timeout(time_left()), self._session() as transport:
                connection = self._connection(transport)
                await self._running(connection, resource)
                base_url = connection.get_base_url()
                async with _sdk_context(
                    httpx.AsyncClient(
                        base_url=base_url,
                        headers={
                            "User-Agent": connection.user_agent,
                            **connection.headers,
                            "OPEN-SANDBOX-API-KEY": connection.get_api_key(),
                        },
                        transport=transport,
                        timeout=time_left(),
                        follow_redirects=False,
                        trust_env=False,
                    )
                ) as http:
                    # The lifecycle route authenticates its read of this sandbox's sidecar.
                    client = LifecycleClient(base_url).set_async_httpx_client(http)
                    try:
                        response = await get_sandbox_network_policy.asyncio_detailed(
                            client=client, sandbox_id=resource.id
                        )
                    except TypeError, ValueError, KeyError:
                        raise OpenSandboxPolicyError(
                            "OpenSandbox returned an invalid egress policy status"
                        ) from None
                if response.status_code in {401, 403}:
                    raise OpenSandboxAccessError("OpenSandbox refused the egress policy read")
                status = response.parsed
                if (
                    response.status_code != 200
                    or not isinstance(status, PolicyStatusResponse)
                    or status.status != "ok"
                    or status.enforcement_mode != "dns+nft"
                    or isinstance(status.policy, Unset)
                ):
                    raise OpenSandboxPolicyError("OpenSandbox did not confirm dns+nft enforcement")
                policy = status.policy.to_dict()
                try:
                    observed = NetworkPolicy.model_validate(policy, extra="forbid")
                except ValidationError:
                    raise OpenSandboxPolicyError(
                        "OpenSandbox returned an invalid egress policy"
                    ) from None
                if policy.get("defaultAction") != "deny" or (observed.egress or []) != (
                    self._egress_policy.egress or []
                ):
                    raise OpenSandboxPolicyError(
                        "OpenSandbox active egress rules differ from the pinned policy"
                    )
            time_left()

        try:
            now = time.monotonic()
            remaining = time_left(8)
            assert remaining is not None
            with probe_deadline(now + remaining):
                asyncio.run(verify())
        except TimeoutError:
            raise OpenSandboxPolicyError(
                "OpenSandbox egress policy verification timed out"
            ) from None
        except (SandboxException, httpx.HTTPError) as exc:
            raise _failure(exc) from None

    def _credentials(self) -> dict[str, str]:
        environment = self._credential_environment
        if environment is None:
            environment = settings()
        credentials: dict[str, str] = {}
        for name in self._credential_names:
            value = environment.get(name)
            if (
                not _CREDENTIAL_NAME.fullmatch(name)
                or name.startswith(_CONTROL_PREFIXES)
                or name == self._control_key_env
                or value == self._api_key
            ):
                raise OpenSandboxPolicyError("Remote credential list includes a forbidden variable")
            if not value or "\x00" in value:
                raise OpenSandboxPolicyError("A required remote model credential is unavailable")
            credentials[name] = value
        return credentials

    def prepare(
        self,
        resource: SandboxResource,
        bundle: Path,
        *,
        base_commit: str,
        base_tree: str,
        bundle_ref: str,
        config_path: str,
        binding: Binding,
        checkpoint: Callable[[], None],
        record: Callable[[dict[str, object]], None] | None = None,
        overlay: Mapping[str, bytes] | None = None,
    ) -> dict[str, object]:
        if (
            binding.run_id != resource.run_id
            or binding.workspace != WORKSPACE
            or binding.resource_id != resource.id
        ):
            raise OpenSandboxOwnershipError(
                "OpenSandbox preparation binding differs from its resource"
            )
        self.verify_egress(resource)
        checkpoint()
        credentials = self._credentials()
        return install_base(
            self,
            resource,
            bundle,
            base_commit=base_commit,
            base_tree=base_tree,
            bundle_ref=bundle_ref,
            config_path=config_path,
            binding=binding,
            credentials=credentials,
            checkpoint=checkpoint,
            record=record,
            overlay=overlay,
        )

    def _upload(
        self,
        resource: SandboxResource,
        data: bytes | IOBase,
        target: str,
        *,
        checksum: str,
        size: int,
        checkpoint: Callable[[], None] | None,
    ) -> None:
        path = _remote_path(target)
        temporary = f"{path}.pending-{uuid4().hex}"

        async def upload() -> None:
            async with self._attached(resource, timeout=120) as backend:
                sandbox = await backend.get_sandbox()
                await self._call(
                    backend,
                    (
                        "sh",
                        "-ec",
                        'test "$(realpath -e -- "$(dirname -- "$1")")" = '
                        '"$(dirname -- "$1")" && test ! -L "$1" && test ! -L "$2"',
                        "sh",
                        path,
                        temporary,
                    ),
                    8,
                )
                command = (
                    "sh",
                    "-ec",
                    'test "$(wc -c < "$1" | tr -d "[:space:]")" = "$2" && '
                    'test "$(sha256sum -- "$1" | cut -d " " -f 1)" = "$3" && '
                    'test ! -L "$4" && mv -fT -- "$1" "$4"',
                    "sh",
                    temporary,
                    str(size),
                    checksum,
                    path,
                )
                if checkpoint is not None:
                    checkpoint()
                try:
                    # The execd wire format expresses octal permissions as decimal digits.
                    await sandbox.files.write_file(temporary, data, mode=600)
                    if checkpoint is not None:
                        checkpoint()
                    await self._call(backend, command, 30)
                finally:
                    await self._call(backend, ("rm", "-f", "--", temporary), 8)

        asyncio.run(upload())

    def upload(
        self,
        resource: SandboxResource,
        source: Path,
        target: str,
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        with source.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            checksum = hashlib.file_digest(file, "sha256").hexdigest()
            file.seek(0)
            assert isinstance(file, IOBase)
            self._upload(
                resource, file, target, checksum=checksum, size=size, checkpoint=checkpoint
            )

    def write_file(
        self,
        resource: SandboxResource,
        target: str,
        data: bytes,
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        self._upload(
            resource,
            data,
            target,
            checksum=hashlib.sha256(data).hexdigest(),
            size=len(data),
            checkpoint=checkpoint,
        )

    def read_file(self, resource: SandboxResource, path: str) -> bytes:
        path = _remote_path(path)
        name = path.removeprefix(f"{SCRATCH}/")
        if name not in _CONTROL_READS and not _LEASE_REQUEST.fullmatch(name):
            raise OpenSandboxPolicyError("OpenSandbox file is outside the allowed control reads")

        async def read() -> bytes:
            async with self._attached(resource) as backend:
                await self._call(backend, _file_check(path), 8)
                return await (await backend.get_sandbox()).files.read_bytes(path)

        return asyncio.run(read())

    def download(self, resource: SandboxResource, source: str, target: Path) -> None:
        source = _remote_path(source)
        name = source.removeprefix(f"{SCRATCH}/")
        if name not in _ARCHIVE_OUTPUTS and not _ARCHIVE_BUNDLE.fullmatch(name):
            raise OpenSandboxPolicyError("OpenSandbox file is outside the allowed archive outputs")

        async def download(file: BinaryIO) -> None:
            async with self._attached(resource, timeout=120) as backend:
                await self._call(backend, _file_check(source), 8)
                sandbox = await backend.get_sandbox()
                async with aclosing(await sandbox.files.read_bytes_stream(source)) as chunks:
                    async for chunk in chunks:
                        file.write(chunk)

        descriptor, name = tempfile.mkstemp(dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as file:
                asyncio.run(download(file))
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
