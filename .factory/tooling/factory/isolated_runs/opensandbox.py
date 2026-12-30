"""Manage only the current project's resources on one pinned OpenSandbox origin."""

import asyncio
import hashlib
import json
import logging
import os
import re
import ssl
import sys
import tempfile
import time
from codecs import lookup
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from datetime import timedelta
from email.message import Message
from functools import partial
from io import BytesIO, IOBase
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal, TypedDict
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
from opensandbox.models.execd import (
    Execution,
    ExecutionComplete,
    ExecutionHandlers,
    ExecutionInit,
    OutputMessage,
    RunCommandOpts,
)
from opensandbox.models.sandboxes import (
    Host,
    NetworkPolicy,
    NetworkRule,
    SandboxFilter,
    SandboxInfo,
    Volume,
)
from opensandbox.services.command import Commands
from pydantic import ValidationError
from pydantic_ai.workspaces import WorkspaceError, WorkspaceRef
from pydantic_ai_harness.opensandbox_sandbox import OpenSandboxBackend

from factory.environment import settings
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import COLLECT_OUTPUT, Run
from factory.isolated_runs.docker import (
    OWNER_LABEL,
    RUN_LABEL,
    RUNTIME_PYTHON,
    SANDBOX_CODEX_HOME,
    SANDBOX_GROUPS,
    SCRATCH,
    WORKSPACE,
)
from factory.isolated_runs.observation_stream import (
    OBSERVATION_CHUNK_BYTES,
    OBSERVATION_OUTER_EVENT_BYTES,
    ObservationError,
    ObservationRequest,
    _constant,
    _unique,
)
from factory.isolated_runs.observation_transport import (
    FIRST_FRAME_SECONDS,
    OPEN_SECONDS,
    REMOTE_REAP_SECONDS,
    ObservationRetirementUnknown,
    ObservationSession,
    ReceiverOutput,
    check_file_cancellation,
    file_cancellation,
)
from factory.isolated_runs.observer import (
    SUPERVISED_EXITS,
    check_observer_output,
    observer_command,
    supervised_observer,
)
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
    SandboxRuntime,
)
from factory.isolated_runs.opensandbox_transfer import install_base, runtime_receiver_command
from factory.isolated_runs.probe_deadline import probe_deadline, time_left
from factory.isolated_runs.sandbox_qualification import SandboxQualification
from factory.isolated_runs.worktree import receiver_command, source_observation_command
from factory.runtime.history.artifact_ref import ARTIFACT_CHUNK_BYTES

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
    "SandboxRuntime",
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
_ARCHIVE_OUTPUTS = {"receiver.log"}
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
_SDK_CLOSE_SECONDS: ContextVar[float | None] = ContextVar("factory_opensandbox_close", default=None)


class _SDKLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _SDK_REQUEST.get()


_SDK_LOG_FILTER = _SDKLogFilter()


class _Redirect(ValueError):
    pass


def _utf8_event_stream(headers: httpx.Headers) -> bool:
    content_types = headers.get_list("content-type")
    if len(content_types) != 1:
        return False
    content_type = Message()
    content_type["content-type"] = content_types[0]
    if content_type.get_content_type() != "text/event-stream":
        return False
    try:
        return all(
            isinstance(value, str) and lookup(value).name == "utf-8"
            for name, value in content_type.get_params(failobj=[])
            if name == "charset"
        )
    except LookupError:
        return False


def _event_data(record: bytes) -> bytes | None:
    data = bytearray()
    has_data = False
    for raw in BytesIO(record):
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if not line or line.startswith(b":"):
            continue
        field, _, value = line.partition(b":")
        value = value.removeprefix(b" ")
        if field == b"data":
            if has_data:
                data.extend(b"\n")
            data.extend(value)
            has_data = True
        elif field not in {b"event", b"id", b"retry"}:
            raise ObservationError("invalid")
    return bytes(data) if has_data else None


def _validate_outer_event(record: bytes, *, legacy: bool) -> None:
    """Refuse input the pinned SDK could otherwise ignore or silently coerce."""
    try:
        text = record.decode("utf-8")
        # HTTPX's line iterator also splits these characters. The capped wire
        # gate and the SDK must agree on LF/CRLF boundaries before decoding data.
        if any(separator in text for separator in "\v\f\x1c\x1d\x1e\x85\u2028\u2029") or (
            "\r" in text.replace("\r\n", "")
        ):
            raise ObservationError("invalid")
        raw = record.strip() if legacy else _event_data(record)
        if raw is None:
            return  # Standard SSE comments and metadata carry no observation data.
        if legacy and (b"\n" in raw or b"\r" in raw):
            raise ObservationError("invalid")
        event = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant)
    except ObservationError:
        raise
    except ValueError, RecursionError:
        raise ObservationError("invalid") from None
    if not isinstance(event, dict) or type(event.get("timestamp")) is not int:
        raise ObservationError("invalid")
    kind = event.get("type")
    if not isinstance(kind, str) or kind not in {
        "init",
        "stdout",
        "stderr",
        "execution_complete",
        "execution_count",
        "ping",
        "error",
    }:
        raise ObservationError("invalid")
    if kind in {"init", "stdout", "stderr"} and not isinstance(event.get("text"), str):
        raise ObservationError("invalid")
    if event.get("text") is not None and not isinstance(event["text"], str):
        raise ObservationError("invalid")
    if event.get("results") is not None or kind != "error" and event.get("error") is not None:
        raise ObservationError("invalid")
    for key in ("execution_count", "execution_time"):
        value = event.get(key)
        if value is not None and type(value) is not int:
            raise ObservationError("invalid")
    if kind == "error":
        details = event.get("error")
        if not isinstance(details, dict):
            raise ObservationError("invalid")
        exit_code = details.get("exit_code")
        if exit_code is not None and type(exit_code) is not int:
            raise ObservationError("invalid")
        if any(
            value is not None and not isinstance(value, str)
            for value in (details.get("ename"), details.get("evalue"))
        ):
            raise ObservationError("invalid")
        trace = details.get("traceback")
        if (
            trace is not None
            and not isinstance(trace, str)
            and (not isinstance(trace, list) or any(not isinstance(line, str) for line in trace))
        ):
            raise ObservationError("invalid")


class _ObservationBody(httpx.AsyncByteStream):
    """Limit the raw bytes before the SDK accumulates an event or body."""

    def __init__(self, stream: httpx.AsyncByteStream, *, observer: _Transport | None):
        self._stream = stream
        self._observer = observer

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._observer is None:
            size = 0
            async for data in self._stream:
                size += len(data)
                if size > OBSERVATION_OUTER_EVENT_BYTES:
                    raise ObservationError("limit")
                yield data
            return

        record = bytearray()
        line_size = 0
        legacy: bool | None = None
        carriage_return = False
        first = True
        async for data in self._stream:
            received_at = time.monotonic()
            for byte in data:
                if not record:
                    # The SDK consumes a single event at a time, even when several
                    # arrived together. Preserve the first read across split events.
                    self._observer.observation_received_at = received_at
                if len(record) >= OBSERVATION_OUTER_EVENT_BYTES:
                    raise ObservationError("limit")
                record.append(byte)
                if byte != 10:
                    line_size += 1
                    carriage_return = byte == 13
                    if legacy is None and byte not in b" \t\r\v\f\xef\xbb\xbf":
                        legacy = byte in b"{["
                    continue
                if legacy is not None and (
                    line_size == 0 or not legacy and line_size == 1 and carriage_return
                ):
                    event = bytes(record)
                    _validate_outer_event(
                        event.removeprefix(b"\xef\xbb\xbf") if first else event, legacy=legacy
                    )
                    first = False
                    record.clear()
                    yield event
                line_size = 0
        if record:
            raise ObservationError("interrupted")

    async def aclose(self) -> None:
        await self._stream.aclose()


async def _close[T](close: Callable[[], Awaitable[T]]) -> T:
    try:
        remaining = time_left(_SDK_CLOSE_SECONDS.get())
    except TimeoutError:
        # Cancellation of the request may already be unwinding. Bound cleanup independently.
        remaining = 0
    async with asyncio.timeout(remaining):
        stop = file_cancellation.get()
        if remaining is None or stop is None or stop.owner is not asyncio.current_task():
            return await close()
        # Preserve the original task and deadline, including nested response closes.
        previous, stop.closing = stop.closing, True
        try:
            return await close()
        finally:
            stop.closing = previous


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
        self.observation_resource: str | None = None
        self.observation_admission: asyncio.Future[None] | None = None
        self.reap_deadline: float | None = None
        self.observation_execution: str | None = None
        self.observation_received_at: float | None = None
        self.observation_sent = False
        self.observation_retired = False
        self.collect_output: tuple[str, int] | None = None
        self.collect_get_sent = False
        self.collect_stream: _CollectBody | None = None

    def collect_reader_closed(self) -> bool:
        return not self.collect_get_sent or (
            self.collect_stream is not None and self.collect_stream.closed
        )

    async def _guard_collect_response(self, response: httpx.Response, size: int) -> None:
        assert isinstance(response.stream, httpx.AsyncByteStream)
        self.collect_stream = _CollectBody(response.stream, closed=response.is_closed)
        response.stream = self.collect_stream
        length = response.headers.get("content-length")
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
            or length is not None
            and length != str(size)
        ):
            await response.aclose()
            raise OpenSandboxPolicyError("OpenSandbox collect response size or encoding changed")

    def _observe_request(self, request: httpx.Request, resource: str) -> bool:
        lifecycle = f"/v1/sandboxes/{resource}"
        entry = f"{lifecycle}/proxy/44772/command"
        path = request.url.path
        execution = self.observation_execution
        if request.method == "POST" and path == entry and not request.url.query:
            if self.observation_sent:
                raise ObservationError("binding")
            return True
        if request.method == "GET":
            if (
                self.observation_retired
                and self.collect_output is not None
                and path == f"{lifecycle}/proxy/44772/files/download"
            ):
                return False
            if path == lifecycle and not request.url.query:
                return False
            if path in {f"{lifecycle}/endpoints/44772", f"{lifecycle}/endpoints/18080"} and (
                request.url.params.multi_items() == [("use_server_proxy", "true")]
            ):
                return False
        if execution and (
            request.method == "GET"
            and path == f"{entry}/status/{execution}"
            and not request.url.query
            or request.method == "DELETE"
            and path == entry
            and request.url.params.multi_items() == [("id", execution)]
        ):
            return False
        raise ObservationError("binding")

    async def _guard_observation_response(self, response: httpx.Response, *, follows: bool) -> None:
        if (
            response.is_redirect
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            await response.aclose()
            raise ObservationError("binding")
        events = follows and response.status_code == 200
        if events and not _utf8_event_stream(response.headers):
            await response.aclose()
            raise ObservationError("invalid")
        if response.is_stream_consumed:
            if len(response.content) > OBSERVATION_OUTER_EVENT_BYTES:
                raise ObservationError("limit")
            if events:
                self.observation_received_at = time.monotonic()
        else:
            assert isinstance(response.stream, httpx.AsyncByteStream)
            response.stream = _ObservationBody(response.stream, observer=self if events else None)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (request.url.scheme, request.url.host, request.url.port) != (
            self.origin.scheme,
            self.origin.host,
            self.origin.port,
        ):
            raise _Redirect("OpenSandbox endpoint differs from the pinned origin")
        observer = self.observation_resource is not None
        follows = False
        if self.observation_resource is not None:
            follows = self._observe_request(request, self.observation_resource)
            request.headers["accept-encoding"] = "identity"
        collect = self.collect_output if request.url.path.endswith("/files/download") else None
        if collect is not None:
            collect_resource, _ = collect
            if (
                request.method != "GET"
                or request.url.path
                != f"/v1/sandboxes/{collect_resource}/proxy/44772/files/download"
                or request.url.params.multi_items() != [("path", f"{SCRATCH}/{COLLECT_OUTPUT}")]
                or "range" in request.headers
                or self.collect_get_sent
            ):
                raise OpenSandboxPolicyError("OpenSandbox collect path or range changed")
            request.headers["accept-encoding"] = "identity"
        create = request.method == "POST" and request.url.path == "/v1/sandboxes"
        try:
            # A shielded SDK cancellation can try a cleanup request after the deadline.
            async with asyncio.timeout(time_left()):
                if follows:
                    if (
                        self.observation_admission is not None
                        and self.observation_admission.cancelled()
                    ):
                        raise asyncio.CancelledError
                    self.observation_sent = True
                if collect is not None:
                    check_file_cancellation()
                    self.collect_get_sent = True
                response = await super().handle_async_request(request)
        except httpx.ConnectError, httpx.ConnectTimeout:
            if create:
                self.create_unsent = True
            if follows:
                self.observation_sent = False
            if collect is not None:
                self.collect_get_sent = False
            raise
        if collect is not None:
            await self._guard_collect_response(response, collect[1])
        elif observer:
            await self._guard_observation_response(response, follows=follows)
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


class _CollectBody(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, *, closed: bool) -> None:
        self._stream = stream
        self.closed = closed

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def aclose(self) -> None:
        await _close(self._stream.aclose)
        self.closed = True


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


def _observation_failure(error: BaseException) -> ObservationError:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ObservationError):
            return ObservationError(current.code)
        current = current.__cause__ or current.__context__
    return ObservationError("binding" if _access(error) else "interrupted")


async def _retire_command(
    commands: Commands,
    execution: str | None,
    initialized_at: float | None,
    *,
    deadline: float | None,
) -> None:
    if execution is None or initialized_at is None:
        raise ObservationRetirementUnknown()
    try:
        loop = asyncio.get_running_loop()
        now = loop.time()
        remaining = time_left(REMOTE_REAP_SECONDS)
        assert remaining is not None
        limit = now + remaining
        deadline = limit if deadline is None else min(deadline, limit)
        if deadline <= now:
            raise ObservationRetirementUnknown()
        async with asyncio.timeout_at(deadline):
            # Init identifies the command before its supervisor may handle signals.
            # Leave at least half the reap budget for status, interrupt and exit proof.
            grace = REMOTE_REAP_SECONDS / 2
            delay = min(initialized_at + grace, deadline - grace) - now
            if delay > 0:
                await asyncio.sleep(delay)
            status = await commands.get_command_status(execution)
            if status.id != execution or status.running is None:
                raise ObservationRetirementUnknown()
            if status.running:
                await commands.interrupt(execution)
            while status.running is True:
                await asyncio.sleep(0.025)
                status = await commands.get_command_status(execution)
                if status.id != execution:
                    raise ObservationRetirementUnknown()
            if status.running is False and status.exit_code in SUPERVISED_EXITS:
                return
    except TimeoutError, SandboxException, httpx.HTTPError, ObservationError:
        raise ObservationRetirementUnknown() from None
    raise ObservationRetirementUnknown()


async def _await_command(
    command: asyncio.Task[Execution], transport: _Transport, admission: asyncio.Future[None]
) -> Execution:
    # Up to init, the SDK is the only source of the identity required for retirement.
    def ended(_: asyncio.Task[Execution]) -> None:
        if not admission.done():
            admission.set_result(None)

    command.add_done_callback(ended)
    try:
        await admission
    except asyncio.CancelledError:
        if not transport.observation_sent or transport.observation_execution is not None:
            command.cancel()
        else:
            # Share the original reap window with the exact status check. The init
            # callback stops the stream before data even if both arrive together.
            try:
                remaining = time_left(REMOTE_REAP_SECONDS)
            except TimeoutError:
                remaining = 0.0
            assert remaining is not None
            transport.reap_deadline = asyncio.get_running_loop().time() + remaining
        async with asyncio.timeout_at(transport.reap_deadline):
            await command
        raise
    return await command


async def _follow_command(
    commands: Commands,
    argv: tuple[str, ...],
    output: ReceiverOutput,
    transport: _Transport,
    duration: float,
    record_execution: Callable[[str], Awaitable[None]] | None,
    *,
    collect: bool = False,
) -> int:
    execution: str | None = None
    initialized_at: float | None = None
    complete = False
    admission: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    transport.observation_admission = admission
    transport.reap_deadline = None

    async def initialized(event: ExecutionInit) -> None:
        nonlocal execution, initialized_at
        if execution is not None or not _ID.fullmatch(event.id):
            raise ObservationError("binding")
        transport.observation_execution = execution = event.id
        initialized_at = asyncio.get_running_loop().time()
        if record_execution is not None:
            await record_execution(execution)
        if admission.cancelled():
            raise asyncio.CancelledError
        admission.set_result(None)

    async def stdout(message: OutputMessage) -> None:
        received_at = transport.observation_received_at
        if execution is None or received_at is None:
            raise ObservationError("binding")
        raw = message.text.encode("utf-8")
        for start in range(0, len(raw), OBSERVATION_CHUNK_BYTES):
            await output.stdout(
                raw[start : start + OBSERVATION_CHUNK_BYTES], received_at=received_at
            )

    async def stderr(message: OutputMessage) -> None:
        output.stderr(message.text.encode("utf-8"))

    async def completed(_event: ExecutionComplete) -> None:
        nonlocal complete
        if complete or execution is None:
            raise ObservationError("invalid")
        complete = True

    retired = False
    try:
        output.started()
        command = commands.run(
            list(argv),
            opts=RunCommandOpts(working_directory=WORKSPACE, timeout=timedelta(seconds=duration)),
            handlers=ExecutionHandlers(
                on_init=initialized,
                on_stdout=stdout,
                on_stderr=stderr,
                on_execution_complete=completed,
                skip_accumulation=True,
            ),
        )
        received = await _await_command(asyncio.create_task(command), transport, admission)
        if execution is None or received.id != execution:
            raise ObservationError("binding")
        status = await commands.get_command_status(execution)
        retired = (
            status.id == execution
            and status.running is False
            and status.exit_code in SUPERVISED_EXITS
        )
        transport.observation_retired = retired
        if (
            not retired
            or status.exit_code != received.exit_code
            or status.exit_code == 0
            and not complete
        ):
            raise ObservationError("interrupted")
        assert status.exit_code is not None
        if received.error is not None and status.exit_code == 0:
            raise ObservationError("invalid")
        return status.exit_code
    finally:
        if (transport.observation_sent or execution is not None) and not retired:
            await _retire_command(
                commands, execution, initialized_at, deadline=transport.reap_deadline
            )
            transport.observation_retired = True
        if not collect and (
            transport.observation_retired or not transport.observation_sent and execution is None
        ):
            output.retired()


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


class _WorkerExchangeVolume(TypedDict, total=False):
    volumes: list[Volume]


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
        digest = image.rsplit("@", maxsplit=1)[-1]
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
        return asyncio.run(self._create(run_id, image, {}))

    def create_qualified(self, run: Run, qualification: SandboxQualification) -> SandboxResource:
        target = qualification.target
        if str(self._origin).rstrip("/") != target.origin or self._egress_policy.egress != [
            NetworkRule(action="allow", target=name) for name in target.egress_targets
        ]:
            raise OpenSandboxAccessError(
                "OpenSandbox qualification differs from the selected server"
            )
        try:
            exchange, login = qualification.create_mounts(run, self.project_id)
        except (OSError, ValueError) as exc:
            raise OpenSandboxAccessError("OpenSandbox qualification was rejected") from exc
        volumes = [
            Volume(
                name="factory-worker-groups",
                host=Host(path=str(exchange)),
                mountPath=SANDBOX_GROUPS,
                readOnly=True,
            )
        ]
        if login is not None:
            volumes.append(
                Volume(
                    name="factory-stand-codex",
                    host=Host(path=str(login)),
                    mountPath=SANDBOX_CODEX_HOME,
                    readOnly=True,
                )
            )
        assert run.image is not None
        return asyncio.run(self._create(run.id, run.image, {"volumes": volumes}))

    async def _create(
        self, run_id: str, image: str, mounts: _WorkerExchangeVolume
    ) -> SandboxResource:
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
                    **mounts,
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

    async def follow_observation(
        self,
        resource: SandboxResource,
        request: ObservationRequest,
        output: ObservationSession,
        *,
        runtime: str | None,
        record_execution: Callable[[str], Awaitable[None]] | None = None,
    ) -> int:
        duration = FIRST_FRAME_SECONDS + request.lease_ms / 1_000
        if runtime is None:
            receiver = source_observation_command(SCRATCH, *request.arguments())
        else:
            receiver = runtime_receiver_command(
                runtime,
                "--detached-runtime",
                runtime,
                "observe",
                SCRATCH,
                *request.arguments(),
                installed=True,
            )
        command = supervised_observer(receiver[0], receiver, duration)
        deadline = time.monotonic() + OPEN_SECONDS + request.lease_ms / 1_000 + REMOTE_REAP_SECONDS
        async with self._scoped_receiver(resource, deadline) as (sandbox, transport):
            return await _follow_command(
                sandbox.commands, command, output, transport, duration, record_execution
            )

    async def execute_collect(
        self,
        resource: SandboxResource,
        request: str,
        output: ReceiverOutput,
        *,
        runtime: str | None,
        deadline: float,
        record_execution: Callable[[str], Awaitable[None]] | None,
    ) -> int:
        return await self._execute_bounded_receiver(
            resource, "collect", (request,), output, runtime, deadline, record_execution
        )

    async def execute_terminal_observe(
        self,
        resource: SandboxResource,
        request: str,
        output: ReceiverOutput,
        *,
        runtime: str | None,
        deadline: float,
        record_execution: Callable[[str], Awaitable[None]] | None,
    ) -> int:
        return await self._execute_bounded_receiver(
            resource, "observe", ("terminal", request), output, runtime, deadline, record_execution
        )

    async def confirm_supervised_command_exit(
        self, resource: SandboxResource, execution: str, *, deadline: float, wait: bool = False
    ) -> bool:
        """Read exact command status using the same resource-scoped SDK authority."""
        if not _ID.fullmatch(execution):
            return False
        async with (
            asyncio.timeout(deadline - time.monotonic()),
            self._scoped_receiver(resource, deadline) as (sandbox, transport),
        ):
            transport.observation_execution = execution
            while True:
                status = await sandbox.commands.get_command_status(execution)
                if status.id != execution:
                    return False
                if status.running is False:
                    return status.exit_code in SUPERVISED_EXITS
                if status.running is not True or not wait:
                    return False
                await asyncio.sleep(0.25)

    async def _execute_bounded_receiver(
        self,
        resource: SandboxResource,
        action: Literal["collect", "observe"],
        arguments: tuple[str, ...],
        output: ReceiverOutput,
        runtime: str | None,
        deadline: float,
        record_execution: Callable[[str], Awaitable[None]] | None,
    ) -> int:
        duration = output.command_seconds
        if runtime is None:
            receiver = receiver_command(action, SCRATCH, *arguments, posix=True)
            python = ".factory/.venv/bin/python"
        else:
            receiver = runtime_receiver_command(
                runtime, "--detached-runtime", runtime, action, SCRATCH, *arguments, installed=True
            )
            python = receiver[0]
        command = supervised_observer(python, receiver, duration)
        async with self._collect_receiver(resource, deadline, output) as (sandbox, transport):
            return await _follow_command(
                sandbox.commands,
                command,
                output,
                transport,
                duration,
                record_execution,
                collect=True,
            )

    @asynccontextmanager
    async def _collect_receiver(
        self, resource: SandboxResource, deadline: float, output: ReceiverOutput
    ) -> AsyncIterator[tuple[Sandbox, _Transport]]:
        # Command retirement does not close the SDK response and transport. Keep
        # the permit through their confirmed teardown, including a failed read.
        check_file_cancellation()
        transport = None
        failure: BaseException | None = None
        try:
            async with self._scoped_receiver(resource, deadline) as (sandbox, transport):
                try:
                    check_file_cancellation()
                    yield sandbox, transport
                except (Exception, asyncio.CancelledError) as exc:
                    failure = exc
        except Exception, asyncio.CancelledError:
            if transport is not None:
                raise ObservationRetirementUnknown() from None
            raise
        assert transport is not None
        if (
            isinstance(failure, ObservationRetirementUnknown)
            or not transport.collect_reader_closed()
        ):
            raise ObservationRetirementUnknown() from None
        if transport.observation_retired or (
            not transport.observation_sent and transport.observation_execution is None
        ):
            output.retired()
        if isinstance(failure, (SandboxException, WorkspaceError, httpx.HTTPError, _Redirect)):
            raise _observation_failure(failure) from None
        if failure is not None:
            raise failure

    @asynccontextmanager
    async def _scoped_receiver(
        self, resource: SandboxResource, deadline: float
    ) -> AsyncIterator[tuple[Sandbox, _Transport]]:
        close_limit = _SDK_CLOSE_SECONDS.set(REMOTE_REAP_SECONDS)
        transport: _Transport | None = None
        try:
            with probe_deadline(deadline):
                async with self._session() as scoped_transport:
                    transport = scoped_transport
                    transport.observation_resource = resource.id
                    connection = self._connection(transport)
                    await self._running(connection, resource)
                    client = await Sandbox.connect(
                        resource.id,
                        connection_config=connection,
                        connect_timeout=timedelta(seconds=FIRST_FRAME_SECONDS),
                        skip_health_check=True,
                    )
                    async with _sdk_context(client) as sandbox:
                        yield sandbox, transport
        except OpenSandboxOwnershipError, OpenSandboxPolicyError, OpenSandboxAccessError:
            raise ObservationError("binding") from None
        except (SandboxException, WorkspaceError, httpx.HTTPError, _Redirect) as exc:
            raise _observation_failure(exc) from None
        finally:
            _SDK_CLOSE_SECONDS.reset(close_limit)
            if (
                transport is not None
                and transport.observation_sent
                and not transport.observation_retired
            ):
                raise ObservationRetirementUnknown() from None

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
        runtime: SandboxRuntime | None = None,
    ) -> dict[str, object]:
        if (
            binding.run_id != resource.run_id
            or binding.workspace != WORKSPACE
            or binding.resource_id != resource.id
            or binding.worker_scope is not None
            and (
                not binding.opensandbox
                or binding.worker_scope.address.factory_id != self.project_id
            )
        ):
            raise OpenSandboxOwnershipError(
                "OpenSandbox preparation binding differs from its resource"
            )
        if runtime is not None:
            image_id = runtime.image.rsplit("@", maxsplit=1)[-1]
            if (
                resource.image != runtime.image
                or not _DIGEST.fullmatch(image_id)
                or resource.image_id != image_id
            ):
                raise OpenSandboxPolicyError("OpenSandbox Runtime image differs from its pin")
            intake, scope = binding.intake, binding.worker_scope
            if (
                binding.mode != "container"
                or intake is None
                or scope is None
                or (scope.address.run_id, scope.resource_id, scope.start_attempt_id)
                != (binding.run_id, binding.resource_id, binding.start_attempt_id)
                or binding.base_sha != base_commit
                or (runtime.payload.graph_sha256, runtime.payload.policy_sha256)
                != (intake.graph_sha256, intake.policy_sha256)
            ):
                raise OpenSandboxPolicyError("OpenSandbox Runtime payload differs from its intake")
            if self._credential_names:
                raise OpenSandboxPolicyError("OpenSandbox Runtime requires server-side credentials")
        self.verify_egress(resource)
        checkpoint()
        credentials = {} if binding.worker_scope is not None else self._credentials()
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
            runtime=runtime,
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

    async def download_collect(
        self,
        resource: SandboxResource,
        file: BinaryIO,
        size: int,
        output: ReceiverOutput,
        *,
        installed: bool,
        deadline: float,
        record_execution: Callable[[str], Awaitable[None]] | None,
    ) -> None:
        source = f"{SCRATCH}/{COLLECT_OUTPUT}"
        duration = min(output.command_seconds, 8)
        stat_command = (
            "sh",
            "-ec",
            'test -f "$1" && test "$(realpath -e -- "$1")" = "$1" && '
            'test "$(stat -c "%h:%a:%s" -- "$1")" = "1:600:$2"',
            "sh",
            source,
            str(size),
        )
        python = RUNTIME_PYTHON if installed else ".factory/.venv/bin/python"
        async with (
            self._collect_receiver(resource, deadline, output) as (sandbox, transport),
            asyncio.timeout(time_left()) as phase,
        ):
            status = await _follow_command(
                sandbox.commands,
                supervised_observer(python, stat_command, duration),
                output,
                transport,
                duration,
                record_execution,
                collect=True,
            )
            if status != 0:
                raise OpenSandboxPolicyError("OpenSandbox collect output metadata differs")
            check_file_cancellation()
            transport.collect_output = (resource.id, size)
            received = 0
            # Once GET is sent, a session stop needs the actual response to prove closure.
            stop = file_cancellation.get()
            if stop is not None and stop.owner is asyncio.current_task():
                stop.acquiring = phase
            try:
                chunks = await sandbox.files.read_bytes_stream(
                    source, chunk_size=ARTIFACT_CHUNK_BYTES
                )
            finally:
                if stop is not None and stop.acquiring is phase:
                    stop.acquiring = None
            try:
                check_file_cancellation()
                async for chunk in chunks:
                    received += len(chunk)
                    if received > size:
                        raise OpenSandboxPolicyError("OpenSandbox collect output exceeds its size")
                    file.write(chunk)
            finally:
                try:
                    await _close(chunks.aclose)
                except Exception, asyncio.CancelledError:
                    raise ObservationRetirementUnknown() from None
            if received != size:
                raise OpenSandboxPolicyError("OpenSandbox collect output is incomplete")
        check_file_cancellation()
