"""Docker environment operations for a host-owned isolated run."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Annotated, Protocol, TypedDict

import httpx
from pydantic import BaseModel, ConfigDict, Field

from factory.git_environment import checkout_environment
from factory.install_source import OwnedFile
from factory.isolated_runs.observer import (
    SUPERVISED_EXITS,
    check_observer_output,
    observer_command,
    supervised_observer,
)
from factory.isolated_runs.probe_deadline import probe_deadline, time_left
from factory.isolated_runs.worktree import receiver_command, source_observation_command
from factory.locations import CheckoutIdentity, Installation, physical_checkout
from factory.paths import DOCKER_REVIEW_TOOLS, ISOLATED_RUN_MEMORY, LOCAL_ENGINE, LOCAL_METHOD
from factory.paths import RUNTIME as RUNTIME
from factory.paths import RUNTIME_PYTHON as RUNTIME_PYTHON
from factory.paths import SCRATCH as SCRATCH
from factory.paths import WORKSPACE as WORKSPACE
from factory.runtime.workflow_core import lock
from factory.runtime.workspace import BRANCH_PREFIX

_REVIEW_TOOLS_OPTIONS = "rw,exec,nosuid,nodev,mode=0710,uid=0,gid=1001"
_RUNTIME_IMAGE_LOCK = "/opt/factory-runtime/requirements.txt"
_PROJECT_LABEL = "io.overfactory.local-project"
_START_LABEL = "io.overfactory.start-attempt"
_RUNTIME_LABEL = "io.overfactory.runtime"
_WORKSPACE_LABEL = "io.overfactory.checkout"
OWNER_LABEL = "io.overfactory.project"
RUN_LABEL = "io.overfactory.run"
HARNESS_LABEL = "ai.pydantic.workspace"
MANAGED_LABEL = "io.overfactory.managed"
SANDBOX_ID_LABEL = "opensandbox.io/id"
SANDBOX_GROUPS = "/run/overfactory-groups"
SANDBOX_CODEX_HOME = "/root/.codex"
_ID = re.compile(r"[0-9a-f]{64}")
_LOCAL_ID = re.compile(r"[0-9a-f]{32}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_RUNTIME_MODULE = re.compile(r"factory(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+")
_RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
_ENV_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_MIB = 1024**2
_EXEC_INSPECT_BYTES = 256 * 1024
_EXEC_CANDIDATES = 32
_EXEC_POLL_SECONDS = 0.05
_QUALIFICATION_IMAGE_TIMEOUT = 10.0
_CLI = ".factory/tooling/bin/cli"
_VENV_MARKER = "/run/pydantic-ai/overfactory-venv"
_RUNTIME_ACCESS = """\
uid=$(id -u)
for directory do
    if [ ! -d "$directory" ] || [ -L "$directory" ] \
        || [ "$(stat -c %u -- "$directory")" != "$uid" ] \
        || [ ! -r "$directory" ] || [ ! -w "$directory" ] || [ ! -x "$directory" ]; then
        echo "Detached Docker bind ownership or access is incompatible: $directory" >&2
        exit 1
    fi
done
"""
_VENV_CHECK = """\
if [ -e "$1" ] || [ -L "$1" ]; then present=present; else present=missing; fi
if [ ! -f "$2" ]; then
    umask 077
    if [ "$present" = present ]; then printf 'image\\n' > "$2"; else printf 'setup\\n' > "$2"; fi
fi
printf '%s\\n' "$present"
cat -- "$2"
"""


class DockerError(ValueError):
    """Docker execution or ownership could not be established."""


class DockerOwnershipError(DockerError):
    """The container ID or ownership labels disagree with the run's record."""


class DockerCreateRejected(DockerError):
    """The daemon rejected creation and confirms no run-owned resource."""


class DetachedPayload(Protocol):
    @property
    def sha256(self) -> str: ...

    def verified_files(self, root: Path) -> Iterator[tuple[OwnedFile, bytes]]: ...


@dataclass(frozen=True)
class DockerRuntime:
    """An approved detached payload, project copy, image and start for one run."""

    installation: Installation
    payload: DetachedPayload
    project_id: str
    workspace: CheckoutIdentity
    scratch: Path
    start_attempt_id: str
    image_id: str
    endpoint: str | None = None

    @property
    def workspace_key(self) -> str:
        device, inode = self.workspace.root.physical_key
        return hashlib.sha256(f"{device}:{inode}".encode("ascii")).hexdigest()

    def labels(self) -> dict[str, str]:
        return {
            _PROJECT_LABEL: self.project_id,
            _START_LABEL: self.start_attempt_id,
            _RUNTIME_LABEL: self.payload.sha256,
            _WORKSPACE_LABEL: self.workspace_key,
        }


@dataclass(frozen=True)
class Container:
    run_id: str
    id: str
    image_id: str
    running: bool
    status: str
    exit_code: int | None
    oom_killed: bool
    memory_limit_bytes: int = 0
    image_present_before: bool | None = None
    image_pull_seconds: float | None = None
    create_seconds: float | None = None
    start_seconds: float | None = None
    init_pid: int = 0
    managed: bool = False
    project_id: str | None = None
    start_attempt_id: str | None = None
    runtime_sha256: str | None = None
    workspace_key: str | None = None


class DockerSample(TypedDict):
    observed_at: float
    memory_mib: float | None
    memory_limit_mib: float | None
    cpu_seconds: float | None
    network_rx_bytes: int | None


class _DockerRecord(BaseModel):
    model_config = ConfigDict(strict=True)


class _Config(_DockerRecord):
    Labels: dict[str, str] | None


class _State(_DockerRecord):
    Running: bool
    Status: str
    ExitCode: int
    OOMKilled: bool
    Pid: Annotated[int, Field(ge=0)] = 0


class _HostConfig(_DockerRecord):
    Memory: Annotated[int, Field(ge=0)]
    ReadonlyRootfs: bool = False
    Tmpfs: dict[str, str] | None = None


class _Mount(_DockerRecord):
    Type: str
    Source: str
    Destination: str
    RW: bool


def _exact_readonly_bind(mounts: list[_Mount], destination: str, source: Path) -> bool:
    selected = [mount for mount in mounts if mount.Destination == destination]
    return len(selected) == 1 and (selected[0].Type, selected[0].Source, selected[0].RW) == (
        "bind",
        str(source),
        False,
    )


class _Inspect(_DockerRecord):
    Id: str
    Image: str
    Config: _Config
    State: _State
    HostConfig: _HostConfig
    Mounts: list[_Mount] = Field(default_factory=list)


class _ContainerExecs(_DockerRecord):
    Id: str
    ExecIDs: Annotated[list[str], Field(max_length=_EXEC_CANDIDATES)] | None = None


class _ExecCommand(_DockerRecord):
    entrypoint: str
    arguments: list[str] | None
    tty: bool

    @property
    def argv(self) -> tuple[str, ...]:
        return (self.entrypoint, *(self.arguments or ()))


class _ExecInspect(_DockerRecord):
    ID: str
    ContainerID: str
    Running: bool
    ExitCode: int | None
    ProcessConfig: _ExecCommand


@dataclass(frozen=True)
class DockerExecInspection:
    """Bound read-only Engine requests for one verified local Unix socket."""

    endpoint: str
    device: int
    inode: int

    @property
    def path(self) -> Path:
        return Path(self.endpoint.removeprefix("unix://"))

    def _verify_socket(self) -> None:
        info = self.path.stat()
        if not stat.S_ISSOCK(info.st_mode) or (info.st_uid, info.st_dev, info.st_ino) != (
            os.geteuid(),
            self.device,
            self.inode,
        ):
            raise DockerOwnershipError("Docker observation socket changed")

    def _digest(self, command: tuple[str, ...]) -> str:
        value = json.dumps((self.endpoint, self.device, self.inode, command)).encode()
        return hashlib.sha256(value).hexdigest()

    async def _get[Response: _DockerRecord](
        self, transport: httpx.AsyncHTTPTransport, path: str, record: type[Response]
    ) -> Response:
        self._verify_socket()
        try:
            response = await transport.handle_async_request(
                httpx.Request("GET", f"http://localhost{path}")
            )
            try:
                if response.status_code != 200:
                    raise DockerError("Docker execution inspection status is unknown")
                assert isinstance(response.stream, httpx.AsyncByteStream)
                body = bytearray()
                async for data in response.stream:
                    if len(body) + len(data) > _EXEC_INSPECT_BYTES:
                        raise DockerError("Docker execution inspection exceeded its byte limit")
                    body.extend(data)
                parsed = record.model_validate_json(body)
            finally:
                await response.aclose()
        except DockerError:
            raise
        except httpx.HTTPError, OSError, ValueError:
            raise DockerError("Docker execution inspection is unavailable") from None
        self._verify_socket()
        return parsed

    async def _execution(
        self, transport: httpx.AsyncHTTPTransport, container: str, execution: str
    ) -> _ExecInspect:
        if not _ID.fullmatch(container) or not _ID.fullmatch(execution):
            raise DockerOwnershipError("Docker execution identifiers must be full length")
        status = await self._get(transport, f"/exec/{execution}/json", _ExecInspect)
        if (status.ID, status.ContainerID) != (execution, container):
            raise DockerOwnershipError("Docker execution belongs to another resource")
        return status

    async def identify(self, container: str, command: tuple[str, ...]) -> tuple[str, str]:
        """Find the one live exact argv before allowing the foreground pipe to yield frames."""
        if not _ID.fullmatch(container):
            raise DockerOwnershipError("Docker container identifier must be full length")
        async with httpx.AsyncHTTPTransport(uds=str(self.path), trust_env=False) as transport:
            while True:
                listing = await self._get(
                    transport, f"/containers/{container}/json", _ContainerExecs
                )
                executions = listing.ExecIDs or ()
                if listing.Id != container or len(set(executions)) != len(executions):
                    raise DockerOwnershipError("Docker execution listing changed")
                matches = [
                    status.ID
                    for execution in executions
                    if (status := await self._execution(transport, container, execution)).Running
                    and not status.ProcessConfig.tty
                    and status.ProcessConfig.argv == command
                ]
                if len(matches) > 1:
                    raise DockerOwnershipError("Docker observation execution is ambiguous")
                if matches:
                    return matches[0], self._digest(command)
                await asyncio.sleep(_EXEC_POLL_SECONDS)

    async def confirm_exit(self, container: str, execution: str, command_sha256: str) -> bool:
        """Read only the known execution and require a positive supervised exit."""
        async with httpx.AsyncHTTPTransport(uds=str(self.path), trust_env=False) as transport:
            while True:
                status = await self._execution(transport, container, execution)
                if (
                    status.ProcessConfig.tty
                    or self._digest(status.ProcessConfig.argv) != command_sha256
                ):
                    return False
                if not status.Running:
                    return status.ExitCode in SUPERVISED_EXITS
                await asyncio.sleep(_EXEC_POLL_SECONDS)


class _MemoryStats(_DockerRecord):
    usage: int | None = None
    stats: dict[str, int] = Field(default_factory=dict)


class _CPUUsage(_DockerRecord):
    total_usage: int | None = None


class _CPUStats(_DockerRecord):
    cpu_usage: _CPUUsage = Field(default_factory=_CPUUsage)


class _Network(_DockerRecord):
    rx_bytes: int


class _Counters(_DockerRecord):
    memory_stats: _MemoryStats = Field(default_factory=_MemoryStats)
    cpu_stats: _CPUStats = Field(default_factory=_CPUStats)
    networks: dict[str, _Network] | None = None


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, endpoint: str) -> None:
        super().__init__("localhost", timeout=10)
        self.endpoint = endpoint

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(self.timeout)
            connection.connect(self.endpoint)
        except OSError:
            connection.close()
            raise
        self.sock = connection


def _config_path(path: str) -> str:
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise DockerError("Container profile path must be relative to the checkout")
    return f"./{relative.as_posix()}"


def _missing(stderr: str, kind: str, identifier: str) -> bool:
    return any(
        line.strip() == f"{prefix}No such {kind}: {identifier}"
        for prefix in ("", "Error: ", "Error response from daemon: ")
        for line in stderr.splitlines()
    )


class DockerAdapter:
    def __init__(
        self,
        root: Path,
        *,
        credential_names: tuple[str, ...] = (),
        codex_auth_file_env: str | None = None,
        runtime: DockerRuntime | None = None,
    ) -> None:
        self.root = root.resolve(strict=True)
        self.owner = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        self.executable = shutil.which("docker") or "docker"
        if any(_ENV_NAME.fullmatch(name) is None for name in credential_names):
            raise DockerError("Invalid container credential variable name")
        if codex_auth_file_env is not None and (
            _ENV_NAME.fullmatch(codex_auth_file_env) is None
            or codex_auth_file_env in credential_names
        ):
            raise DockerError("Invalid Codex authentication file variable name")
        self.credential_names = credential_names
        self.codex_auth_file_env = codex_auth_file_env
        self.runtime = runtime
        if runtime is not None:
            if (
                _LOCAL_ID.fullmatch(runtime.project_id) is None
                or _LOCAL_ID.fullmatch(runtime.start_attempt_id) is None
                or _IMAGE_ID.fullmatch(runtime.image_id) is None
                or runtime.installation.is_source
                or runtime.workspace.linked
                or not runtime.scratch.is_absolute()
            ):
                raise DockerError("Invalid detached Docker runtime binding")

    def _invocation(
        self, *argv: str, endpoint: str | None = None
    ) -> tuple[tuple[str, ...], dict[str, str] | None]:
        if self.runtime is not None:
            endpoint = self.runtime.endpoint
        host = ("--host", endpoint) if endpoint is not None else ()
        environment = None
        if host:
            environment = dict(os.environ)
            for key in ("DOCKER_CONTEXT", "DOCKER_HOST"):
                environment.pop(key, None)
        return (self.executable, *host, *argv), environment

    def _docker(
        self, *argv: str, allow_failure: bool = False, endpoint: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        timeout = time_left()
        command, environment = self._invocation(*argv, endpoint=endpoint)
        try:
            result = subprocess.run(
                list(command),
                cwd=self.root,
                env=environment,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
            )
        except OSError as exc:
            raise DockerError(f"Docker executable unavailable: {exc.strerror}") from exc
        if result.returncode and not allow_failure:
            raise DockerError(f"Docker {' '.join(argv[:2])}: {result.stderr.strip()}")
        return result

    def find(self, run_id: str) -> tuple[Container, ...]:
        if _RUN_ID.fullmatch(run_id) is None:
            raise DockerError("Invalid isolated run ID")
        result = self._docker(
            "container",
            "ls",
            "--all",
            "--no-trunc",
            "--format",
            "{{.ID}}",
            "--filter",
            f"label={RUN_LABEL}={run_id}",
            "--filter",
            f"label={OWNER_LABEL}={self.owner}",
        )
        found = []
        for container_id in result.stdout.splitlines():
            resource = self.inspect(run_id, container_id)
            if resource is None:
                raise DockerError("Docker resource disappeared during reconciliation")
            found.append(resource)
        return tuple(found)

    def inspect(self, run_id: str, container_id: str) -> Container | None:
        record = self._inspect_record(container_id)
        if record is None:
            return None
        labels = record.Config.Labels or {}
        if labels.get(RUN_LABEL) != run_id:
            raise DockerOwnershipError("Docker run label disagrees with the run record")
        if labels.get(OWNER_LABEL) != self.owner or labels.get(HARNESS_LABEL) != "true":
            raise DockerOwnershipError("Docker container ownership does not match the run record")
        if self.runtime is not None:
            if record.Image != self.runtime.image_id or any(
                labels.get(key) != value for key, value in self.runtime.labels().items()
            ):
                raise DockerOwnershipError("Detached Docker runtime or start identity differs")
            if not record.HostConfig.ReadonlyRootfs:
                raise DockerOwnershipError("Detached Docker root filesystem is not read-only")
            self._check_runtime_mounts(record.Mounts)
            self._check_review_tools_mount(record.HostConfig.Tmpfs)
        return self._container(run_id, record, managed=labels.get(MANAGED_LABEL) == "true")

    def _inspect_record(self, container_id: str) -> _Inspect | None:
        if _ID.fullmatch(container_id) is None:
            raise DockerError("Expected a full Docker container ID")
        result = self._docker(
            "container",
            "inspect",
            "--format",
            "{{json .}}",
            "--",
            container_id,
            allow_failure=True,
        )
        if result.returncode:
            if _missing(result.stderr, "container", container_id):
                return None
            raise DockerError(f"Docker container inspection failed: {result.stderr.strip()}")
        try:
            record = _Inspect.model_validate_json(result.stdout)
        except ValueError:
            raise DockerError("Docker returned invalid container data") from None
        if record.Id != container_id:
            raise DockerOwnershipError("Docker returned a different full container ID")
        return record

    @staticmethod
    def _container(run_id: str, record: _Inspect, *, managed: bool) -> Container:
        state = record.State
        labels = record.Config.Labels or {}
        return Container(
            run_id,
            record.Id,
            record.Image,
            state.Running,
            state.Status,
            None if state.Running or state.Status == "created" else state.ExitCode,
            state.OOMKilled,
            record.HostConfig.Memory,
            init_pid=state.Pid,
            managed=managed,
            project_id=labels.get(_PROJECT_LABEL),
            start_attempt_id=labels.get(_START_LABEL),
            runtime_sha256=labels.get(_RUNTIME_LABEL),
            workspace_key=labels.get(_WORKSPACE_LABEL),
        )

    def sandbox_container(
        self,
        run_id: str,
        sandbox_id: str,
        project_id: str,
        image_id: str,
        exchange: Path,
        *,
        stand_login: Path | None = None,
    ) -> Container:
        """Resolve one pinned OpenSandbox resource on this controller's Docker host."""
        if (
            _RUN_ID.fullmatch(run_id) is None
            or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sandbox_id) is None
            or re.fullmatch(r"[0-9a-f]{32}", project_id) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
        ):
            raise DockerOwnershipError("Invalid OpenSandbox container identity")
        listed = self._docker(
            "container",
            "ls",
            "--all",
            "--no-trunc",
            "--format",
            "{{.ID}}",
            "--filter",
            f"label={SANDBOX_ID_LABEL}={sandbox_id}",
        ).stdout.splitlines()
        if len(listed) != 1:
            raise DockerOwnershipError("OpenSandbox must match exactly one local container")
        record = self._inspect_record(listed[0])
        if record is None or record.Image != image_id:
            raise DockerOwnershipError("OpenSandbox container image identity changed")
        labels = record.Config.Labels or {}
        if (labels.get(SANDBOX_ID_LABEL), labels.get(OWNER_LABEL), labels.get(RUN_LABEL)) != (
            sandbox_id,
            project_id,
            run_id,
        ):
            raise DockerOwnershipError("OpenSandbox container ownership differs")
        if not _exact_readonly_bind(record.Mounts, SANDBOX_GROUPS, exchange):
            raise DockerOwnershipError("OpenSandbox worker socket mount differs")
        self._check_sandbox_login(record, stand_login)
        return self._container(run_id, record, managed=True)

    @staticmethod
    def _check_sandbox_login(record: _Inspect, stand_login: Path | None) -> None:
        protected = PurePosixPath(SANDBOX_CODEX_HOME)
        related = [
            mount
            for mount in record.Mounts
            if PurePosixPath(mount.Destination).is_relative_to(protected)
            or protected.is_relative_to(PurePosixPath(mount.Destination))
        ]
        if stand_login is None and not related:
            return
        if (
            stand_login is None
            or len(related) != 1
            or not _exact_readonly_bind(related, SANDBOX_CODEX_HOME, stand_login)
        ):
            raise DockerOwnershipError("OpenSandbox protected Codex mount differs")

    def _require(self, resource: Container, *, running: bool = False) -> Container:
        current = self.inspect(resource.run_id, resource.id)
        if current is None:
            raise DockerError(f"Docker container {resource.id} is missing")
        if (
            current.image_id,
            current.managed,
            current.project_id,
            current.start_attempt_id,
            current.runtime_sha256,
            current.workspace_key,
        ) != (
            resource.image_id,
            resource.managed,
            resource.project_id,
            resource.start_attempt_id,
            resource.runtime_sha256,
            resource.workspace_key,
        ):
            raise DockerOwnershipError("Docker resource identity differs from the recorded binding")
        if running and (not current.running or current.status != "running"):
            raise DockerError(f"Docker container {resource.id} is {current.status}")
        return current

    def require_image(self, image: str, image_id: str) -> None:
        try:
            started = time.monotonic()
            remaining = time_left(_QUALIFICATION_IMAGE_TIMEOUT)
            assert remaining is not None
            with probe_deadline(started + remaining):
                actual = self._image_id(image)
        except TimeoutError, subprocess.TimeoutExpired:
            raise DockerError("OpenSandbox qualification image inspection timed out") from None
        if actual != image_id:
            raise DockerOwnershipError("OpenSandbox qualification image identity differs")

    def require_detached_image(self, image: str, *, expected_endpoint: str | None = None) -> str:
        if _IMAGE_ID.fullmatch(image) is None:
            raise DockerError("Installed Docker requires a provisioned local image ID (sha256:…)")
        endpoint = self.runtime.endpoint if self.runtime is not None else None
        if not endpoint and not os.environ.get("DOCKER_CONTEXT"):
            endpoint = os.environ.get("DOCKER_HOST")
        if not endpoint:
            endpoint = self._docker(
                "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
            ).stdout.strip()
        if not endpoint.startswith("unix:///"):
            raise DockerError("Installed Docker requires a local rootless Docker Unix socket")
        if expected_endpoint is not None and endpoint != expected_endpoint:
            raise DockerOwnershipError("Installed Docker socket changed since submission")
        socket_path = Path(endpoint.removeprefix("unix://"))
        if not socket_path.is_socket() or socket_path.stat().st_uid != os.geteuid():
            raise DockerError("Installed Docker socket must belong to the Control user")
        info = self._docker(
            "info",
            "--format",
            "{{.OSType}} {{.CgroupVersion}} {{.CgroupDriver}} {{json .SecurityOptions}}",
        ).stdout.strip()
        if not info.startswith("linux 2 systemd ") or '"name=rootless"' not in info:
            raise DockerError(
                "Installed Docker requires rootless Linux Engine with systemd cgroup v2"
            )
        if self._image_id(image) != image:
            raise DockerError("Installed Docker image is unavailable. Provision the pinned image.")
        return endpoint

    def _image_id(self, image: str) -> str | None:
        result = self._docker(
            "image", "inspect", "--format", "{{.Id}}", "--", image, allow_failure=True
        )
        if result.returncode:
            if _missing(result.stderr, "image", image) or _missing(result.stderr, "object", image):
                return None
            raise DockerError(f"Docker image inspection failed: {result.stderr.strip()}")
        image_id = result.stdout.strip()
        if (
            not image_id.startswith("sha256:")
            or _ID.fullmatch(image_id.removeprefix("sha256:")) is None
        ):
            raise DockerError("Docker returned an invalid image ID")
        return image_id

    def _codex_auth_mount(self, scratch: Path) -> Path | None:
        variable = self.codex_auth_file_env
        if variable is None:
            return None
        value = os.environ.get(variable)
        if not value or not Path(value).is_absolute():
            raise DockerError(f"{variable} must identify an absolute Codex authentication file")
        try:
            path = Path(value)
            info = path.lstat()
            canonical = path.resolve(strict=True)
        except OSError:
            raise DockerError(
                f"Cannot access the Codex authentication file named by {variable}"
            ) from None
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or canonical.is_relative_to(scratch)
            or "," in str(canonical)
        ):
            raise DockerError(f"{variable} must name a private regular file outside run scratch")
        return canonical

    def _runtime_paths(self, scratch: Path, *, run_id: str | None = None) -> tuple[Path, Path]:
        assert self.runtime is not None
        workspace = self.runtime.workspace.root.directory
        source = self.runtime.installation.home.directory
        if scratch != self.runtime.scratch or scratch.resolve() != scratch:
            raise DockerError("Detached Docker scratch differs from the run binding")
        staged = scratch.with_name(f"{scratch.name}.runtime")
        mounts = (workspace, scratch, staged)
        protected: tuple[Path, ...]
        if self.runtime.endpoint is not None:
            projects = self.runtime.installation.projects
            run_home = scratch.parent
            if not run_home.is_relative_to(projects):
                raise DockerError("Installed Docker scratch is outside installed run storage")
            parts = run_home.relative_to(projects).parts
            namespace = Path(ISOLATED_RUN_MEMORY).parts[1:]
            if (
                len(parts) != len(namespace) + 2
                or _LOCAL_ID.fullmatch(parts[0]) is None
                or parts[1:-1] != namespace
                or _RUN_ID.fullmatch(parts[-1]) is None
                or run_id is not None
                and parts[-1] != run_id
                or scratch != run_home / "receiver"
                or workspace != run_home / "checkout"
            ):
                raise DockerError(
                    "Installed Docker binds must name the selected run output and checkout"
                )
            protected = (self.root,)
        else:
            protected = (source, self.root)
        paths = (*mounts, *protected)
        if any("," in str(path) for path in (*paths, source)) or any(
            left.is_relative_to(right) or right.is_relative_to(left)
            for index, left in enumerate(paths[:3])
            for right in paths[index + 1 :]
        ):
            raise DockerError("Detached Docker binds must be separate from the factory and source")
        uid = os.geteuid()
        info = scratch.stat()
        if uid == 0 or info.st_uid != uid or info.st_mode & 0o077:
            raise DockerError("Detached Docker scratch must belong to the non-root Control user")
        checkout = physical_checkout(workspace)
        git_directory = workspace / ".git"
        if (
            checkout.git_dir.directory != git_directory
            or checkout.common_dir.directory != git_directory
            or not git_directory.is_dir()
        ):
            raise DockerError("Detached Docker checkout requires an internal .git directory")
        if checkout != self.runtime.workspace:
            raise DockerError("Detached Docker workspace identity changed")
        if any(path.stat().st_uid != uid for path in (workspace, git_directory)):
            raise DockerError("Detached Docker checkout and .git must belong to Control")
        info = source.stat()
        if (info.st_dev, info.st_ino) != self.runtime.installation.home.physical_key:
            raise DockerError("Detached Docker installation identity changed")
        return workspace, staged

    def _stage_runtime(self, destination: Path) -> None:
        assert self.runtime is not None
        payload = self.runtime.payload
        with lock(destination.with_name(f"{destination.name}.lock"), wait=True):
            if not destination.exists() and not destination.is_symlink():
                with tempfile.TemporaryDirectory(
                    prefix=".factory-runtime-", dir=destination.parent
                ) as temp:
                    staging = Path(temp) / "staging"
                    staging.mkdir(mode=0o700)
                    root = staging / "payload"
                    root.mkdir(mode=0o755)
                    for entry, data in payload.verified_files(
                        self.runtime.installation.home.directory
                    ):
                        target = root / entry.path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                        target.chmod(entry.mode)
                    for directory, _, _ in root.walk():
                        directory.chmod(0o755)
                    staging.rename(destination)
            self._verify_staged_runtime(destination)

    def _verify_staged_runtime(self, destination: Path) -> None:
        assert self.runtime is not None
        info = destination.lstat()
        if (
            destination.resolve() != destination
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise DockerError("Detached Docker runtime staging directory is not private")
        root = destination / "payload"
        if root.resolve() != root or not root.is_dir() or root.stat().st_mode & 0o022:
            raise DockerError("Invalid detached Docker runtime bind")
        verified = {root / entry.path for entry, _ in self.runtime.payload.verified_files(root)}
        for parent, directories, files in root.walk():
            if any((parent / name).is_symlink() for name in directories) or any(
                parent / name not in verified for name in files
            ):
                raise DockerError("Unexpected entry in detached Docker runtime")

    def _check_runtime_mounts(self, mounts: list[_Mount]) -> None:
        binds = [mount for mount in mounts if mount.Type == "bind"]
        expected = {RUNTIME, WORKSPACE, SCRATCH}
        if self.codex_auth_file_env is not None:
            expected.add(f"{SANDBOX_CODEX_HOME}/auth.json")
        if len(binds) != len(expected) or {mount.Destination for mount in binds} != expected:
            raise DockerOwnershipError("Detached Docker mount set differs")
        by_target = {mount.Destination: mount for mount in binds}
        scratch = Path(by_target[SCRATCH].Source)
        assert self.runtime is not None
        workspace = self.runtime.workspace.root.directory
        payload = self.runtime.scratch.with_name(f"{self.runtime.scratch.name}.runtime") / "payload"
        if (
            scratch != self.runtime.scratch
            or any(
                mount.Type != "bind"
                and (mount.Type, mount.Destination)
                not in {
                    ("tmpfs", "/run/pydantic-ai"),
                    ("tmpfs", "/run/overfactory"),
                    ("tmpfs", "/run/overfactory-worker"),
                    ("tmpfs", DOCKER_REVIEW_TOOLS),
                    ("tmpfs", "/tmp"),
                }
                for mount in mounts
            )
            or by_target[WORKSPACE].Source != str(workspace)
            or not by_target[WORKSPACE].RW
            or not by_target[SCRATCH].RW
            or not _exact_readonly_bind(binds, RUNTIME, payload)
        ):
            raise DockerOwnershipError("Detached Docker runtime, workspace or output mount differs")
        if self.codex_auth_file_env is not None:
            if by_target[f"{SANDBOX_CODEX_HOME}/auth.json"].RW:
                raise DockerOwnershipError("Detached Docker authentication mount is writable")

    def _check_review_tools_mount(self, tmpfs: dict[str, str] | None) -> None:
        assert self.runtime is not None
        if self.runtime.endpoint is None:
            return
        options = (tmpfs or {}).get(DOCKER_REVIEW_TOOLS, "")
        if set(options.split(",")) != set(_REVIEW_TOOLS_OPTIONS.split(",")):
            raise DockerOwnershipError("Detached Docker Review tool mount differs")

    def create(
        self,
        run_id: str,
        image: str,
        scratch: Path,
        *,
        before_create: Callable[[], None] | None = None,
    ) -> Container:
        if not image or image.startswith("-"):
            raise DockerError("Invalid Docker image reference")
        if scratch.is_symlink() or not scratch.is_dir():
            raise DockerError("Docker scratch must be an existing run-owned directory")
        scratch = scratch.resolve(strict=True)
        if "," in str(scratch) or scratch == self.root or self.root.is_relative_to(scratch):
            raise DockerError("Invalid Docker scratch path")
        auth = self._codex_auth_mount(scratch)
        runtime = self.runtime
        runtime_options: list[str] = []
        if runtime is not None:
            if image != runtime.image_id and _IMAGE_ID.fullmatch(image.rpartition("@")[2]) is None:
                raise DockerError("Detached Docker requires an immutable image reference")
            workspace, staged = self._runtime_paths(scratch, run_id=run_id)
            if auth is not None and any(auth.is_relative_to(path) for path in (workspace, staged)):
                raise DockerError("Codex authentication must be outside detached Docker binds")
            runtime_options = [
                "--read-only",
                "--tmpfs",
                "/tmp",
                "--tmpfs",
                "/run/overfactory:mode=0710,uid=0,gid=0",
                "--tmpfs",
                "/run/overfactory-worker:mode=0710,uid=0,gid=1001",
                "--mount",
                f"type=bind,source={workspace},target={WORKSPACE}",
                "--mount",
                f"type=bind,source={staged / 'payload'},target={RUNTIME},readonly",
            ]
            for key, value in runtime.labels().items():
                runtime_options.extend(("--label", f"{key}={value}"))
            runtime_options.extend(self._review_tools_mount())
        if self.find(run_id):
            raise DockerError("Docker resource already exists; reconcile it before creating")
        if before_create is not None and auth is None and runtime is None:
            raise DockerError("Qualified Docker Codex credentials are unavailable")
        image_id = self._image_id(image)
        image_present_before = image_id is not None
        pull_seconds = None
        if image_id is None:
            if runtime is not None:
                raise DockerError(
                    "Detached Docker image is unavailable. Provision the pinned image."
                )
            began = time.monotonic()
            self._docker("image", "pull", "--", image)
            pull_seconds = time.monotonic() - began
            image_id = self._image_id(image)
            if image_id is None:
                raise DockerError("Docker image is unavailable after pull")
        if runtime is not None:
            if image_id != runtime.image_id:
                raise DockerOwnershipError("Detached Docker image identity differs")
            self._stage_runtime(staged)
            # The daemon reserves a name atomically across independent Control processes.
            name = f"overfactory-copy-{runtime.workspace_key}"
        else:
            name = (
                f"overfactory-{self.owner[:16]}-{hashlib.sha256(run_id.encode()).hexdigest()[:24]}"
            )
        environment = [argument for key in self.credential_names for argument in ("--env", key)]
        auth_mount = (
            ("--mount", f"type=bind,source={auth},target=/root/.codex/auth.json,readonly")
            if auth is not None
            else ()
        )
        began = time.monotonic()
        security = (
            ("--security-opt=no-new-privileges", "--label", f"{MANAGED_LABEL}=true")
            if before_create is not None
            else ()
        )
        if before_create is not None:
            before_create()
        result = self._docker(
            "container",
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--init",
            *security,
            *runtime_options,
            "--label",
            f"{RUN_LABEL}={run_id}",
            "--label",
            f"{OWNER_LABEL}={self.owner}",
            "--label",
            f"{HARNESS_LABEL}=true",
            "--pids-limit",
            "2048",
            "--mount",
            f"type=bind,source={scratch},target={SCRATCH}",
            *auth_mount,
            "--tmpfs",
            "/run/pydantic-ai",
            "--workdir",
            WORKSPACE,
            "--entrypoint",
            "sh",
            *environment,
            "--",
            image_id,
            "-c",
            "while :; do sleep 86400; done",
            allow_failure=True,
        )
        if result.returncode:
            detail = result.stderr.strip()
            if auth is not None:
                detail = detail.replace(str(auth), "<Codex authentication file>")
            if (
                before_create is not None
                and detail.startswith("Error response from daemon:")
                and not self.find(run_id)
            ):
                raise DockerCreateRejected(f"Docker container create: {detail}")
            raise DockerError(f"Docker container create: {detail}")
        create_seconds = time.monotonic() - began
        resource = self.inspect(run_id, result.stdout.strip())
        if resource is None:
            raise DockerError("New Docker resource disappeared during creation")
        return replace(
            resource,
            image_present_before=image_present_before,
            image_pull_seconds=pull_seconds,
            create_seconds=create_seconds,
        )

    def _review_tools_mount(self) -> tuple[str, ...]:
        assert self.runtime is not None
        if self.runtime.endpoint is None:
            return ()
        return ("--tmpfs", f"{DOCKER_REVIEW_TOOLS}:{_REVIEW_TOOLS_OPTIONS}")

    def start(self, resource: Container) -> Container:
        current = self._require(resource)
        self._verify_runtime_for_execution(current)
        if current.status != "created":
            raise DockerError(f"Docker start requires a created container, got {current.status}")
        began = time.monotonic()
        self._docker("container", "start", "--", current.id)
        elapsed = time.monotonic() - began
        started = self._require(current, running=True)
        return replace(
            started,
            image_present_before=resource.image_present_before,
            image_pull_seconds=resource.image_pull_seconds,
            create_seconds=resource.create_seconds,
            start_seconds=elapsed,
        )

    def call(self, resource: Container, argv: tuple[str, ...], *, detach: bool = False) -> str:
        current = self._require(resource, running=True)
        if current.runtime_sha256 is not None and self.runtime is None:
            raise DockerOwnershipError(
                "Detached Docker command requires its approved runtime binding"
            )
        if not argv or not argv[0]:
            raise DockerError("Container command requires an executable")
        if detach:
            return self._docker(
                "container", "exec", "--detach", "--workdir", WORKSPACE, "--", current.id, *argv
            ).stdout
        if current.managed or self.runtime is not None:
            return self._docker(
                "container", "exec", "--workdir", WORKSPACE, "--", current.id, *argv
            ).stdout
        return asyncio.run(self._harness_call(current.id, argv))

    def _verify_runtime_for_execution(self, resource: Container) -> None:
        if resource.runtime_sha256 is None:
            return
        if self.runtime is None or resource.runtime_sha256 != self.runtime.payload.sha256:
            raise DockerOwnershipError(
                "Detached Docker command requires its approved runtime binding"
            )
        _, staged = self._runtime_paths(self.runtime.scratch)
        self._verify_staged_runtime(staged)

    def call_runtime(
        self, resource: Container, module: str, *args: str, detach: bool = False
    ) -> str:
        if self.runtime is None or _RUNTIME_MODULE.fullmatch(module) is None:
            raise DockerError("Detached Docker requires a module from the approved factory package")
        if resource.runtime_sha256 is None:
            raise DockerOwnershipError("Docker container has no approved runtime payload")
        self._verify_runtime_for_execution(resource)
        return self.call(resource, self._runtime_argv(module, *args), detach=detach)

    @staticmethod
    def _runtime_argv(module: str, *args: str) -> tuple[str, ...]:
        return (
            RUNTIME_PYTHON,
            "-I",
            "-B",
            "-c",
            "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
            "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True)",
            f"{RUNTIME}/{LOCAL_ENGINE}",
            module,
            *args,
        )

    def observation_argv(
        self, resource: Container, extra: tuple[str, str], duration: float
    ) -> tuple[tuple[str, ...], dict[str, str] | None]:
        command = self._observation_supervisor(resource, extra, duration)
        return self._observation_invocation(resource, command)

    def bound_observation_argv(
        self,
        resource: Container,
        extra: tuple[str, str],
        duration: float,
        nonce: str,
        inspection: DockerExecInspection,
    ) -> tuple[tuple[str, ...], dict[str, str] | None, tuple[str, ...]]:
        command = self._observation_supervisor(resource, extra, duration, nonce=nonce)
        inspection._verify_socket()
        argv, env = self._observation_invocation(resource, command, endpoint=inspection.endpoint)
        return argv, env, command

    def observation_inspection(self) -> DockerExecInspection | None:
        """Use the approved endpoint or an explicit source rootless Unix endpoint."""
        if sys.platform != "linux":
            return None
        endpoint = None
        if self.runtime is not None:
            endpoint = self.runtime.endpoint
        elif not os.environ.get("DOCKER_CONTEXT"):
            endpoint = os.environ.get("DOCKER_HOST")
        if not endpoint or not endpoint.startswith("unix:///"):
            return None
        try:
            info = Path(endpoint.removeprefix("unix://")).stat()
        except OSError:
            return None
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            return None
        result = self._docker(
            "info",
            "--format",
            "{{.OSType}} {{.CgroupVersion}} {{.CgroupDriver}} {{json .SecurityOptions}}",
            endpoint=endpoint,
        )
        if (
            not result.stdout.startswith("linux 2 systemd ")
            or '"name=rootless"' not in result.stdout
        ):
            return None
        inspection = DockerExecInspection(endpoint, info.st_dev, info.st_ino)
        inspection._verify_socket()
        return inspection

    def _observation_supervisor(
        self, resource: Container, extra: tuple[str, str], duration: float, *, nonce: str = ""
    ) -> tuple[str, ...]:
        current = self._require(resource, running=True)
        self._verify_runtime_for_execution(current)
        if (identity := current.runtime_sha256) is None:
            receiver = source_observation_command(SCRATCH, *extra)
        else:
            receiver = self._runtime_argv(
                "factory.isolated_runs.receiver",
                "--detached-runtime",
                identity,
                "observe",
                SCRATCH,
                *extra,
            )
        return supervised_observer(
            receiver[0], receiver, duration, stdin=True, reservation_nonce=nonce
        )

    def _observation_invocation(
        self, resource: Container, command: tuple[str, ...], *, endpoint: str | None = None
    ) -> tuple[tuple[str, ...], dict[str, str] | None]:
        return self._invocation(
            "container",
            "exec",
            "--interactive",
            "--workdir",
            WORKSPACE,
            "--",
            resource.id,
            *command,
            endpoint=endpoint,
        )

    def collect_argv(
        self, resource: Container, scratch: Path, request: str, duration: float
    ) -> tuple[tuple[str, ...], dict[str, str] | None]:
        current = self._require(resource, running=True)
        self._verify_runtime_for_execution(current)
        if (identity := current.runtime_sha256) is None:
            record = self._inspect_record(current.id)
            mounts = (
                []
                if record is None
                else [mount for mount in record.Mounts if mount.Destination == SCRATCH]
            )
            if len(mounts) != 1 or (mounts[0].Type, mounts[0].Source, mounts[0].RW) != (
                "bind",
                str(scratch),
                True,
            ):
                raise DockerOwnershipError("Docker collect output mount differs")
            receiver = receiver_command("collect", SCRATCH, request, posix=True)
            python = ".factory/.venv/bin/python"
        else:
            if self.runtime is None or self.runtime.scratch != scratch:
                raise DockerOwnershipError("Detached Docker collect output mount differs")
            receiver = self._runtime_argv(
                "factory.isolated_runs.receiver",
                "--detached-runtime",
                identity,
                "collect",
                SCRATCH,
                request,
            )
            python = receiver[0]
        return self._invocation(
            "container",
            "exec",
            "--interactive",
            "--workdir",
            WORKSPACE,
            "--",
            current.id,
            *supervised_observer(python, receiver, duration, stdin=True),
        )

    def observe(self, resource: Container) -> str:
        current = self._require(resource, running=True)
        output = self._docker(
            "container",
            "exec",
            "--workdir",
            "/",
            "--",
            current.id,
            *observer_command(WORKSPACE, SCRATCH),
        )
        return check_observer_output(output.stdout)

    async def _harness_call(self, container_id: str, argv: tuple[str, ...]) -> str:
        from pydantic_ai.workspaces import WorkspaceError, WorkspaceRef
        from pydantic_ai_harness.docker_container import DockerContainer

        # Harness attaches by starting a stopped container. The host alone can authorize a start.
        with tempfile.TemporaryDirectory(prefix="factory-docker-exec-") as temporary:
            guard = Path(temporary) / "docker"
            guard.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = start ]; then printf "%s\\n" "Container stopped" >&2; exit 1; fi\n'
                f'exec {shlex.quote(self.executable)} "$@"\n',
                encoding="utf-8",
            )
            guard.chmod(0o700)
            harness: DockerContainer[None] = DockerContainer(
                working_dir=WORKSPACE, executable=str(guard)
            )
            backend = harness.backend(WorkspaceRef(provider="docker", id=container_id))
            try:
                async with asyncio.timeout(time_left()):
                    result = await backend.run(list(argv), timeout=time_left())
            except TimeoutError:
                raise
            except WorkspaceError as exc:
                raise DockerError(f"Container {argv[0]} failed: {exc}") from exc
        if result.exit_code != 0:
            raise DockerError(
                f"Container {argv[0]} exited {result.exit_code}: {result.stderr.strip()[-2000:]}"
            )
        return result.stdout

    def upload(self, resource: Container, source: Path, target: str) -> None:
        current = self._require(resource, running=True)
        self._docker("container", "cp", "--", str(source), f"{current.id}:{target}")

    def download(self, resource: Container, source: str, target: Path) -> None:
        current = self._require(resource, running=True)
        self._docker("container", "cp", "--", f"{current.id}:{source}", str(target))

    def prepare(
        self,
        resource: Container,
        base_sha: str,
        config_path: str,
        *,
        profile_check: tuple[str, ...] = (),
        record: Callable[[dict[str, object]], None] | None = None,
        scratch: Path | None = None,
    ) -> dict[str, object]:
        if _SHA.fullmatch(base_sha) is None:
            raise DockerError("Expected a full base Git SHA")
        config = (
            f"{RUNTIME}/{LOCAL_METHOD}/factory.yaml"
            if self.runtime is not None and config_path == "method:factory.yaml"
            else _config_path(config_path)
        )
        metrics: dict[str, object] = {}

        def confirmed(stage: str, **values: object) -> None:
            values["last_preparation_stage"] = stage
            metrics.update(values)
            if record is not None:
                record(values)

        began = time.monotonic()
        if self.runtime is not None:
            if scratch is None:
                raise DockerError("Detached Docker preparation requires its run scratch")
            self._require(resource, running=True)
            scratch = scratch.resolve(strict=True)
            _, staged = self._runtime_paths(scratch)
            self._verify_staged_runtime(staged)
            self.call(
                resource,
                ("sh", "-ec", _RUNTIME_ACCESS, "sh", WORKSPACE, f"{WORKSPACE}/.git", SCRATCH),
            )
            head = self.call(
                resource,
                (
                    "git",
                    "--no-optional-locks",
                    "rev-parse",
                    "--show-toplevel",
                    "--absolute-git-dir",
                    "--verify",
                    "HEAD",
                ),
            ).splitlines()
            if head != [WORKSPACE, f"{WORKSPACE}/.git", base_sha]:
                raise DockerError("Detached Docker checkout differs from the pinned base")
        elif scratch is None:
            self._checkout(resource, base_sha)
        else:
            self._checkout(resource, base_sha, scratch=scratch)
        confirmed(
            "checkout", checkout_seconds=time.monotonic() - began, checkout_ready_at=time.time()
        )
        self.call(resource, ("test", "-f", config))
        if self.runtime is not None:
            began = time.monotonic()
            picked_lock = f"{RUNTIME}/{LOCAL_ENGINE}/requirements.txt"
            self.call(
                resource,
                (
                    "sh",
                    "-ec",
                    'cmp -s -- "$1" "$2" || { echo "Factory image dependency lock differs" >&2; exit 1; }',
                    "sh",
                    _RUNTIME_IMAGE_LOCK,
                    picked_lock,
                ),
            )
            result = self.call_runtime(
                resource, "factory.cli", "--_factory-home", RUNTIME, "help", "--json"
            )
            try:
                catalog = json.loads(result)
            except ValueError:
                catalog = None
            if not isinstance(catalog, dict) or not catalog.get("commands"):
                raise DockerError("Detached Docker runtime did not return its command catalog")
            confirmed(
                "environment-check",
                environment_check_seconds=time.monotonic() - began,
                venv_ready_from_image=True,
                runtime_sha256=self.runtime.payload.sha256,
                docker_image_id=resource.image_id,
            )
        else:
            from_image, setup_seconds = self._setup_environment(resource)
            confirmed("venv", setup_seconds=setup_seconds, venv_ready_from_image=from_image)
            began = time.monotonic()
            self.call(resource, (_CLI, "help", "--json"))
            confirmed("environment-check", environment_check_seconds=time.monotonic() - began)
        if profile_check:
            began = time.monotonic()
            self.call(resource, profile_check)
            confirmed("profile-check", profile_check_seconds=time.monotonic() - began)
        return metrics

    def _setup_environment(self, resource: Container) -> tuple[bool, float | None]:
        state = self.call(
            resource, ("sh", "-ec", _VENV_CHECK, "sh", ".factory/.venv", _VENV_MARKER)
        ).splitlines()
        match state:
            case ["present", "image"]:
                return True, None
            case ["present", "setup", duration]:
                return False, float(duration)
            case ["present", "setup"]:
                return False, None
            case ["missing", "setup"]:
                began = time.monotonic()
                self.call(resource, (_CLI, "setup"))
                elapsed = time.monotonic() - began
                self.call(
                    resource,
                    (
                        "sh",
                        "-ec",
                        'printf "setup\\n%s\\n" "$1" > "$2"',
                        "sh",
                        str(elapsed),
                        _VENV_MARKER,
                    ),
                )
                return False, elapsed
            case _:
                raise DockerError("Container virtual environment state changed unexpectedly")

    def _checkout(self, resource: Container, base_sha: str, *, scratch: Path | None = None) -> None:
        branch = f"{BRANCH_PREFIX}{resource.run_id}"
        current = self.call(
            resource,
            ("sh", "-c", "if [ -e .git ]; then git rev-parse --verify -q HEAD || :; fi"),
        ).strip()
        if current == base_sha:
            if self.call(resource, ("git", "branch", "--show-current")).strip() != branch:
                raise DockerError("Docker checkout is not on its run-owned branch")
            return
        if current:
            raise DockerError("Docker checkout already points at a different Git SHA")
        object_format = "sha1" if len(base_sha) == 40 else "sha256"
        with tempfile.TemporaryDirectory(prefix="factory-docker-base-", dir=scratch) as temp:
            pack = Path(temp) / "base.pack"
            with pack.open("wb") as output:
                result = subprocess.run(
                    [
                        "git",
                        "--no-replace-objects",
                        "-C",
                        str(self.root),
                        "pack-objects",
                        "--revs",
                        "--stdout",
                    ],
                    input=f"{base_sha}\n".encode("ascii"),
                    stdout=output,
                    stderr=subprocess.PIPE,
                    env=checkout_environment(),
                    check=False,
                )
            if result.returncode:
                raise DockerError(
                    f"Git base export failed: {result.stderr.decode('utf-8', 'replace')}"
                )
            if scratch is None:
                target = "/tmp/overfactory-base.pack"
                self.upload(resource, pack, target)
            else:
                target = f"{SCRATCH}/{pack.parent.name}/{pack.name}"
            self.call(resource, ("git", "init", f"--object-format={object_format}"))
            self.call(
                resource,
                ("sh", "-c", 'git index-pack --stdin < "$1" && rm -- "$1"', "sh", target),
            )
        self.call(
            resource, ("git", "-c", "core.hooksPath=/dev/null", "checkout", "-b", branch, base_sha)
        )

    def sample(self, resource: Container) -> DockerSample:
        current = self._require(resource)
        counters = self._counters(current) if current.running else _Counters()
        memory = counters.memory_stats
        cached = memory.stats.get("total_inactive_file", memory.stats.get("inactive_file", 0))
        usage = memory.usage
        cpu = counters.cpu_stats.cpu_usage.total_usage
        return {
            "observed_at": time.time(),
            "memory_mib": (usage - cached if cached < usage else usage) / _MIB
            if usage is not None
            else None,
            "memory_limit_mib": current.memory_limit_bytes / _MIB
            if current.memory_limit_bytes
            else None,
            "cpu_seconds": cpu / 1_000_000_000 if cpu is not None else None,
            "network_rx_bytes": (
                sum(network.rx_bytes for network in counters.networks.values())
                if counters.networks is not None
                else None
            ),
        }

    def _counters(self, resource: Container) -> _Counters:
        endpoint = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
        if endpoint is None:
            endpoint = self._docker(
                "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
            ).stdout.strip()
        if not endpoint.startswith("unix://"):
            raise DockerError("Docker resource counters require a local Unix-socket context")
        with closing(_UnixConnection(endpoint.removeprefix("unix://"))) as connection:
            try:
                connection.request(
                    "GET", f"/containers/{resource.id}/stats?stream=false&one-shot=true"
                )
                response = connection.getresponse()
                if response.status != 200:
                    raise DockerError(f"Docker stats request returned HTTP {response.status}")
                return _Counters.model_validate_json(response.read())
            except (OSError, http.client.HTTPException) as exc:
                raise DockerError(
                    f"Docker resource counters are unavailable: {type(exc).__name__}"
                ) from exc
            except ValueError as exc:
                if isinstance(exc, DockerError):
                    raise
                raise DockerError("Docker returned invalid resource counters") from exc

    def stop(self, resource: Container) -> Container:
        current = self._require(resource)
        if current.running:
            self._docker("container", "stop", "--", current.id)
            current = self._require(current)
        if current.running:
            raise DockerError("Docker still reports the container running after stop")
        return current

    def remove(self, resource: Container) -> None:
        current = self._require(resource)
        if current.running:
            raise DockerError("Stop the Docker container before removing it")
        self._docker("container", "rm", "--volumes", "--", current.id)
