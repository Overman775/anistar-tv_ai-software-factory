"""Docker environment operations for a host-owned isolated run."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Annotated, TypedDict

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.workspaces import WorkspaceError, WorkspaceRef
from pydantic_ai_harness.docker_container import DockerContainer

from factory.git_environment import checkout_environment
from factory.isolated_runs.observer import check_observer_output, observer_command
from factory.isolated_runs.probe_deadline import time_left
from factory.runtime.workspace import BRANCH_PREFIX

WORKSPACE = "/workspace"
SCRATCH = "/factory-run"
OWNER_LABEL = "io.overfactory.project"
RUN_LABEL = "io.overfactory.run"
HARNESS_LABEL = "ai.pydantic.workspace"
_ID = re.compile(r"[0-9a-f]{64}")
_RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
_ENV_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_MIB = 1024**2
_CLI = ".factory/tooling/bin/cli"
_VENV_MARKER = "/run/pydantic-ai/overfactory-venv"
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


class _HostConfig(_DockerRecord):
    Memory: Annotated[int, Field(ge=0)]


class _Inspect(_DockerRecord):
    Id: str
    Image: str
    Config: _Config
    State: _State
    HostConfig: _HostConfig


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

    def _docker(self, *argv: str, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
        timeout = time_left()
        try:
            result = subprocess.run(
                [self.executable, *argv],
                cwd=self.root,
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
        labels = record.Config.Labels or {}
        if record.Id != container_id or labels.get(RUN_LABEL) != run_id:
            raise DockerOwnershipError(
                "Docker container ID or run label disagrees with the run record"
            )
        if labels.get(OWNER_LABEL) != self.owner or labels.get(HARNESS_LABEL) != "true":
            raise DockerOwnershipError("Docker container ownership does not match the run record")
        state = record.State
        return Container(
            run_id,
            record.Id,
            record.Image,
            state.Running,
            state.Status,
            None if state.Running or state.Status == "created" else state.ExitCode,
            state.OOMKilled,
            record.HostConfig.Memory,
        )

    def _require(self, resource: Container, *, running: bool = False) -> Container:
        current = self.inspect(resource.run_id, resource.id)
        if current is None:
            raise DockerError(f"Docker container {resource.id} is missing")
        if running and (not current.running or current.status != "running"):
            raise DockerError(f"Docker container {resource.id} is {current.status}")
        return current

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

    def create(self, run_id: str, image: str, scratch: Path) -> Container:
        if not image or image.startswith("-"):
            raise DockerError("Invalid Docker image reference")
        if self.find(run_id):
            raise DockerError("Docker resource already exists; reconcile it before creating")
        if scratch.is_symlink() or not scratch.is_dir():
            raise DockerError("Docker scratch must be an existing run-owned directory")
        scratch = scratch.resolve(strict=True)
        if "," in str(scratch) or scratch == self.root or self.root.is_relative_to(scratch):
            raise DockerError("Invalid Docker scratch path")
        auth = self._codex_auth_mount(scratch)
        image_id = self._image_id(image)
        image_present_before = image_id is not None
        pull_seconds = None
        if image_id is None:
            began = time.monotonic()
            self._docker("image", "pull", "--", image)
            pull_seconds = time.monotonic() - began
            image_id = self._image_id(image)
            if image_id is None:
                raise DockerError("Docker image is unavailable after pull")
        name = f"overfactory-{self.owner[:16]}-{hashlib.sha256(run_id.encode()).hexdigest()[:24]}"
        environment = [argument for key in self.credential_names for argument in ("--env", key)]
        auth_mount = (
            ("--mount", f"type=bind,source={auth},target=/root/.codex/auth.json,readonly")
            if auth is not None
            else ()
        )
        began = time.monotonic()
        result = self._docker(
            "container",
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--init",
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

    def start(self, resource: Container) -> Container:
        current = self._require(resource)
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
        if not argv or not argv[0]:
            raise DockerError("Container command requires an executable")
        if detach:
            return self._docker(
                "container", "exec", "--detach", "--workdir", WORKSPACE, "--", current.id, *argv
            ).stdout
        return asyncio.run(self._harness_call(current.id, argv))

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
    ) -> dict[str, object]:
        if _SHA.fullmatch(base_sha) is None:
            raise DockerError("Expected a full base Git SHA")
        config = _config_path(config_path)
        metrics: dict[str, object] = {}

        def confirmed(stage: str, **values: object) -> None:
            values["last_preparation_stage"] = stage
            metrics.update(values)
            if record is not None:
                record(values)

        began = time.monotonic()
        self._checkout(resource, base_sha)
        confirmed(
            "checkout", checkout_seconds=time.monotonic() - began, checkout_ready_at=time.time()
        )
        self.call(resource, ("test", "-f", config))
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

    def _checkout(self, resource: Container, base_sha: str) -> None:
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
        with tempfile.TemporaryDirectory(prefix="factory-docker-base-") as temp:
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
            target = "/tmp/overfactory-base.pack"
            self.upload(resource, pack, target)
            self.call(resource, ("git", "init", f"--object-format={object_format}"))
            self.call(
                resource, ("sh", "-c", 'git index-pack --stdin < "$1" && rm -- "$1"', "sh", target)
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
