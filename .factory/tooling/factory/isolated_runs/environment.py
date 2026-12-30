"""The host's checked address of an isolated environment."""

import asyncio
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite.isolated_run_registry import Registry
from factory.git_environment import checkout_environment
from factory.isolated_runs import worktree
from factory.isolated_runs.binding import (
    Binding,
    managed_run,
    native_local_route,
    read_binding,
    receiver_binding,
)
from factory.isolated_runs.contracts import (
    COLLECT_HEADER_BYTES,
    COLLECT_OUTPUT,
    COLLECT_REQUEST_BYTES,
    LIVE_COLLECT_SECONDS,
    CollectedArtifacts,
    CollectReceipt,
    CollectRequest,
    ObserverReservation,
    Result,
    Run,
    TerminalObserveRequest,
    decode_collect,
    owned_outputs,
)
from factory.isolated_runs.docker import (
    SCRATCH,
    WORKSPACE,
    Container,
    DockerAdapter,
    DockerError,
    DockerOwnershipError,
    DockerRuntime,
)
from factory.isolated_runs.git_archive import (
    INPUT_REF,
    _secret_path,
    package_base,
    untracked_outputs,
)
from factory.isolated_runs.hosts import ConnectionMaterial, HostTarget, connection_material
from factory.isolated_runs.observation_stream import (
    OBSERVATION_STDERR_BYTES,
    ObservationError,
    ObservationRequest,
)
from factory.isolated_runs.observation_transport import (
    FIRST_FRAME_SECONDS,
    OPEN_SECONDS,
    REMOTE_REAP_SECONDS,
    ObservationRetirementUnknown,
    ObservationSession,
    RecordExecution,
    observation_session,
    pipe_receiver,
)
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxAccessError,
    OpenSandboxOwnershipError,
    SandboxResource,
    SandboxRuntime,
)
from factory.isolated_runs.probe_deadline import probe_deadline, time_left
from factory.isolated_runs.project import (
    config_location,
    git,
    installed_payload,
    overlay_checksums,
    run_config_bytes,
    run_directory,
)
from factory.isolated_runs.receiver_records import Observation
from factory.isolated_runs.run_logs import LOG_NAME, CommandLog
from factory.isolated_runs.sandbox_qualification import SandboxQualification
from factory.isolated_runs.service import (
    installed_launch_environment,
    launch_generation,
    protected_directory,
)
from factory.locations import bind_runtime, copy_grant, resolve_runtime
from factory.project.initialize import require_worktree_setup
from factory.project.profile_io import bound_project_locations
from factory.runtime.commands.boundary import capture_project_command
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    ArtifactDeferred,
    ArtifactPage,
    ArtifactRange,
)
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import atomic_json, digest, graph_identity, relative, require

type Resource = Container | Path | SandboxResource

if TYPE_CHECKING:
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter
    from factory.runtime.implement_runtime import CessationObserver


@dataclass
class _CollectOperation:
    permit: ObserverReservation | None
    retirement_known: bool = True

    def initialized(self, registry: Registry) -> Callable[[str], Awaitable[None]] | None:
        if self.permit is None:
            return None

        async def record(execution: str) -> None:
            assert self.permit is not None
            self.permit = registry.record_terminal_collect_execution(self.permit, execution)

        return record


class _CollectOutput:
    def __init__(self, operation: _CollectOperation, command_seconds: float, *, limit: int) -> None:
        self.command_seconds = command_seconds
        self.operation = operation
        self.limit = limit
        self.reply = bytearray()
        self.stderr_bytes = 0

    def started(self) -> None:
        self.operation.retirement_known = False

    def retired(self) -> None:
        self.operation.retirement_known = True

    async def stdout(self, data: bytes, *, received_at: float | None = None) -> None:
        require(len(self.reply) + len(data) <= self.limit, "Oversized collect receipt")
        self.reply.extend(data)

    def stderr(self, data: bytes) -> None:
        self.stderr_bytes += len(data)
        require(self.stderr_bytes <= OBSERVATION_STDERR_BYTES, "Oversized collect diagnostics")


@dataclass(frozen=True)
class CollectedFile:
    receipt: CollectReceipt
    stream: BinaryIO
    path: Path

    def retain(self, target: Path) -> None:
        require(
            os.path.samestat(self.path.lstat(), os.fstat(self.stream.fileno()))
            and not os.path.lexists(target),
            "Collect output was replaced or its retained name already exists",
        )
        self.path.rename(target)


async def _verify_collect_file(
    file: BinaryIO, receipt: CollectReceipt, sealed: BinaryIO | None = None
) -> None:
    before = os.fstat(file.fileno())
    require(
        stat.S_ISREG(before.st_mode)
        and before.st_nlink == 1
        and before.st_uid == os.geteuid()
        and stat.S_IMODE(before.st_mode) == 0o600
        and before.st_size == receipt.size,
        "Collect output identity or length differs",
    )
    measured = sha256()
    remaining = receipt.size
    while remaining:
        chunk = file.read(min(remaining, ARTIFACT_CHUNK_BYTES))
        require(chunk, "Incomplete collect output")
        measured.update(chunk)
        remaining -= len(chunk)
        if sealed is not None:
            sealed.write(chunk)
        await asyncio.sleep(0)
    after = os.fstat(file.fileno())
    require(
        not file.read(1)
        and measured.hexdigest() == receipt.sha256
        and (after.st_mtime_ns, after.st_ctime_ns, after.st_size)
        == (before.st_mtime_ns, before.st_ctime_ns, before.st_size),
        "Collect output digest or identity differs",
    )
    file.seek(0)


def read_collect_header(file: BinaryIO, limit: int) -> bytes:
    size = int.from_bytes(file.read(4))
    require(0 < size <= limit, "Invalid collect framing length")
    payload = file.read(size)
    require(len(payload) == size, "Incomplete collect header")
    return payload


def read_collected_artifacts(
    file: BinaryIO,
    request: CollectRequest,
    receipt: CollectReceipt,
) -> ArtifactPage | ArtifactDeferred:
    header = read_collect_header(file, COLLECT_HEADER_BYTES)
    framed = decode_collect(CollectedArtifacts, header, COLLECT_HEADER_BYTES)
    reply = framed.reply(request)
    total = file.tell()
    if isinstance(reply, ArtifactPage):
        total += sum(entry.descriptor.size for entry in reply.entries)
    require(total == receipt.size, "Collect artifact body length differs")
    return reply


def require_setup_support(run: Run) -> None:
    # Controller setup runs before the Receiver can launch trusted Linux commands.
    require(
        not run.worktree_setup or sys.platform == "darwin",
        "Worktree setup requires macOS. Use a project without worktree_setup on Linux.",
    )


class WorktreeSetupHeld(ValueError):
    """A setup failed or may still be running. It must never be dispatched again by polling."""

    def __init__(self, message: str, diagnostic: dict[str, object] | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class SandboxLost(ValueError):
    """An authoritative response and complete listing confirm loss of a known sandbox."""


def sandbox_adapter(
    target: HostTarget,
    project_id: str,
    material: ConnectionMaterial,
    *,
    credential_names: tuple[str, ...] = (),
) -> OpenSandboxAdapter:
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter

    return OpenSandboxAdapter(
        endpoint=target.origin,
        api_key=material.api_key,
        tls=material.tls,
        project_id=project_id,
        control_key_env=target.key_env,
        credential_names=credential_names,
        egress_targets=target.egress_targets,
    )


class Environment:
    def __init__(self, root: Path, run: Run):
        self.root = root
        self.run = run
        self.locations = bound_project_locations(root)
        self._payload = (
            installed_payload(self.locations.installation, run)
            if self.locations is not None
            else None
        )
        require(
            run.detached_approval is None or self._payload is not None,
            "Detached Runtime requires installed Control",
        )
        if run.private_input is not None:
            require(
                self.locations is not None
                and launch_generation(self.locations.installation) == run.private_generation,
                "Private Worktree requires the installed generation approved at submission",
            )
        self.directory = relative(run_directory(root, run.id), "receiver")
        self.sandbox: OpenSandboxAdapter | None = None
        self.sandbox_qualification: SandboxQualification | None = None
        self.connection_generation: str | None = None
        absent = run.resource_id is None and run.create_intent is None
        settling = run.stop_reason or run.operation in {"stop", "archive"}
        needs_remote = not run.lost_resource and not (absent and settling)
        if (target := run.target) is not None and needs_remote:
            project_id = Registry(root).project_id()
            require(project_id, "Remote run has no controller project identity")
            assert project_id is not None
            material = connection_material(root, target)
            self.sandbox = sandbox_adapter(
                target,
                project_id,
                material,
                credential_names=run.credential_names,
            )
            self.connection_generation = material.generation
            if target.qualification is not None:
                self.sandbox_qualification = SandboxQualification(
                    root, target, target.qualification
                )
        self.engine = (
            DockerAdapter(
                root,
                credential_names=run.credential_names,
                codex_auth_file_env=run.codex_auth_file_env,
                runtime=self._docker_runtime(),
            )
            if run.mode == "container" and run.target is None
            else None
        )

    def _docker_runtime(self) -> DockerRuntime | None:
        run = self.run
        approval = run.docker_approval
        if approval is None or run.copy_grant is None:
            require(
                approval is None or run.resource_id is None, "Docker resource has no checkout grant"
            )
            return None
        require(self.locations is not None, "Detached Docker requires installed Control")
        assert self.locations is not None
        installation = self.locations.installation
        assert run.image is not None and run.start_attempt_id is not None
        grant = run.copy_grant
        require(
            grant == copy_grant(self.locations, grant.checkout, run.id),
            "Detached Docker copy belongs to another reservation",
        )
        grant.verify()
        assert self._payload is not None
        project_id = Registry(self.root).project_id()
        require(project_id is not None, "Detached Docker requires a Control project identity")
        assert project_id is not None
        return DockerRuntime(
            installation,
            self._payload,
            project_id,
            grant.checkout,
            self.directory,
            run.start_attempt_id,
            run.image,
            approval.endpoint,
        )

    def detached_checkout(self) -> Path:
        run = self.run
        assert run.docker_approval is not None and run.base is not None
        directory = self.directory.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        checkout = relative(directory, "checkout")
        if not checkout.exists():
            with tempfile.TemporaryDirectory(prefix="docker-checkout-", dir=directory) as temporary:
                temporary_root = Path(temporary)
                bundle = temporary_root / "base.bundle"
                copy = temporary_root / "checkout"
                copy.mkdir(mode=0o700)
                package_base(self.root, run.base.commit, bundle)
                object_format = "sha1" if len(run.base.commit) == 40 else "sha256"
                git(copy, "init", "--template=", f"--object-format={object_format}", umask=0o022)
                git(copy, "fetch", "--no-tags", str(bundle), INPUT_REF, umask=0o022)
                git(copy, "checkout", "-b", f"worktree/factory-{run.id}", "FETCH_HEAD", umask=0o022)
                copy.rename(checkout)
        require(
            git(checkout, "rev-parse", "--verify", "HEAD") == run.base.commit
            and not git(checkout, "status", "--porcelain", "--untracked-files=normal"),
            "Detached Docker checkout differs from approved clean base",
        )
        return checkout

    @property
    def managed(self) -> bool:
        return managed_run(self.run)

    @property
    def remote_directory(self) -> str:
        return (
            SCRATCH if self.engine is not None or self.sandbox is not None else str(self.directory)
        )

    def cessation_observer(self, *, stop: bool = False) -> CessationObserver:
        from factory.runtime.implement_runtime import bound_cessation_observer

        return bound_cessation_observer(
            native_local=native_local_route(
                self.run.mode,
                installed=self.locations is not None,
                has_intake=self.run.intake is not None,
                remote=self.run.target is not None,
            ),
            stop=stop,
        )

    def reconcile(self) -> Resource | None:
        run = self.run
        if run.lost_resource:
            return None
        if run.target and self.sandbox is None:
            return None
        if run.docker_approval is not None and run.copy_grant is None:
            require(run.create_intent is None, "Docker create intent has no checkout grant")
            return None
        if self.sandbox is not None:
            return self._reconcile_sandbox()
        if run.mode == "shared":
            require(
                run.resource_id is None or run.resource_id == str(self.root),
                "Shared run checkout binding changed",
            )
            return self.root if run.resource_id is not None else None
        if self.engine is None:
            path = worktree.inspect(self.root, run)
            require(
                run.resource_id is None or path is not None and str(path) == run.resource_id,
                "Previously recorded worktree is unavailable or changed",
            )
            return path
        if run.resource_id is not None:
            resource = self.engine.inspect(run.id, run.resource_id)
            if resource is None:
                require(
                    (
                        run.cleanup_requested
                        or run.operation == "cleanup"
                        and run.result_id is not None
                    )
                    and not self.engine.find(run.id),
                    "Previously recorded Docker container is missing or replaced",
                )
            else:
                require(
                    resource.image_id == run.image_id, "Docker image ID differs from the receipt"
                )
            return resource
        found = self.engine.find(run.id)
        require(len(found) <= 1, "Several Docker containers match this run")
        return found[0] if found else None

    def _reconcile_sandbox(self) -> SandboxResource | None:
        run, sandbox = self.run, self.sandbox
        assert sandbox is not None
        if run.lost_resource:
            return None
        if run.resource_id is not None:
            observed = sandbox.inspect(run.id, run.resource_id)
            if observed is not None:
                require(
                    (observed.image, observed.image_id, observed.platform)
                    == (run.image, run.image_id, run.platform),
                    "OpenSandbox image or platform differs from the recorded environment",
                )
                return observed
            if sandbox.find(run.id):
                raise OpenSandboxOwnershipError("OpenSandbox ownership needs reconciliation")
            if run.cleanup_requested or run.operation == "cleanup" and run.result_id is not None:
                return None
            raise SandboxLost("The selected server confirmed that the sandbox was lost")
        found = sandbox.find(run.id)
        if len(found) > 1 or found and not run.create_intent:
            raise OpenSandboxOwnershipError("OpenSandbox ownership needs reconciliation")
        return found[0] if found else None

    def _verify_preparation_base(self, verify_predecessor: Callable[[Run], None] | None) -> None:
        if self.run.predecessor is not None:
            require(verify_predecessor is not None, "Predecessor custody was not verified")
            assert verify_predecessor is not None
            verify_predecessor(self.run)
            Registry(self.root).compare_predecessor(self.run)

    def create(
        self,
        *,
        before_docker_create: Callable[[], None] | None = None,
        verify_predecessor: Callable[[Run], None] | None = None,
    ) -> Resource:
        self._verify_preparation_base(verify_predecessor)
        if self.sandbox is not None:
            assert self.run.image is not None
            if self.sandbox_qualification is not None:
                return self.sandbox.create_qualified(self.run, self.sandbox_qualification)
            return self.sandbox.create(self.run.id, self.run.image)
        if self.run.mode == "shared":
            return self.root
        if self.engine is None:
            return worktree.create(self.root, self.run)
        require(self.run.image, "Run needs a pinned Docker image reference")
        assert self.run.image is not None
        if self.run.docker_approval is not None:
            require(
                self.engine.runtime is not None, "Detached Docker requires a prepared copy grant"
            )
            self.engine.require_detached_image(self.run.image)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if before_docker_create is not None:
            return self.engine.create(
                self.run.id, self.run.image, self.directory, before_create=before_docker_create
            )
        return self.engine.create(self.run.id, self.run.image, self.directory)

    def sandbox_exchange(self) -> Path:
        stand, sandbox, start = self.sandbox_qualification, self.sandbox, self.run.start_attempt_id
        require(
            stand is not None and sandbox is not None and start is not None,
            "OpenSandbox worker exchange has no pinned start",
        )
        assert stand is not None and sandbox is not None and start is not None
        stand.require_deployment(self.run)
        return stand.exchange(sandbox.project_id, self.run.id, start)

    def sandbox_login(self) -> Path | None:
        stand = self.sandbox_qualification
        if stand is None:
            return None
        try:
            return stand.login_directory(self.run)
        except (OSError, ValueError) as exc:
            raise OpenSandboxAccessError("OpenSandbox protected Codex lease was rejected") from exc

    def prepare(
        self,
        resource: Resource,
        *,
        record: Callable[[dict[str, object]], None] | None = None,
        checkpoint: Callable[[], None] | None = None,
        verify_predecessor: Callable[[Run], None] | None = None,
    ) -> dict[str, object]:
        run = self.run
        require(run.base is not None, "Run needs a pinned base")
        assert run.base is not None
        if isinstance(resource, SandboxResource):
            require(checkpoint is not None, "OpenSandbox preparation needs a controller checkpoint")
            assert checkpoint is not None
            return self._prepare_sandbox(resource, record, checkpoint, verify_predecessor)
        self._verify_preparation_base(verify_predecessor)
        if isinstance(resource, Path):
            if run.mode == "shared":
                require(
                    resource == self.root
                    and git(resource, "rev-parse", "--verify", "HEAD") == run.base.commit
                    and not git(resource, "status", "--porcelain", "--untracked-files=normal"),
                    "Shared checkout differs from the pinned clean base",
                )
                assert run.intake is not None
                require(
                    not untracked_outputs(resource, owned_outputs(run.intake.graph)),
                    "Shared output scope overlaps preexisting untracked files",
                )
                action = "prepare-shared"
            else:
                action = "prepare-managed-worktree"
            if self.locations is not None:
                require(run.intake is not None, "Installed Worktree requires qualified intake")
                self.bind(str(resource))
                if run.private_input is not None:
                    worktree.materialize_supplemental(self.root, resource, run)
                if run.worktree_setup:
                    require(record is not None, "Worktree setup needs a preparation checkpoint")
                    assert record is not None
                    self._prepare_worktree_setup(resource, action, record)
                else:
                    self.call(resource, action)
                result: dict[str, object] = {"last_preparation_stage": "profile-check"}
                if record is not None:
                    record(result)
                return result
            if run.mode == "shared" or run.intake is not None:
                self.bind(str(resource))
                command = worktree.receiver_command(action, str(self.directory))
            else:
                command = worktree.receiver_command("prepare-worktree", run.config_path)
            result = worktree.prepare(resource, command)
            if record is not None:
                record({**result, "last_preparation_stage": "profile-check"})
            self.bind(str(resource))
        else:
            assert self.engine is not None
            if self.run.docker_approval is not None:
                self.bind(WORKSPACE, resource_id=resource.id)
                result = self.engine.prepare(
                    resource,
                    run.base.commit,
                    run.config_path,
                    record=record,
                    scratch=self.directory,
                )
                self.call(resource, "prepare-docker", checkpoint=checkpoint)
                if record is not None:
                    record({"last_preparation_stage": "profile-check"})
                return {**result, "last_preparation_stage": "profile-check"}
            action = "prepare-docker" if self.managed else "preflight"
            command = worktree.receiver_command(action, run.config_path, posix=True)
            if run.overlay_sha256 is not None:
                command = (*command, run.overlay_sha256)
            if self.managed:
                self.bind(WORKSPACE, resource_id=resource.id)
            result = self.engine.prepare(
                resource,
                run.base.commit,
                run.config_path,
                profile_check=command,
                record=record,
                scratch=self.directory if self.managed else None,
            )
            if not self.managed:
                self.bind(WORKSPACE, resource_id=resource.id)
        return result

    def _prepare_worktree_setup(
        self, resource: Path, action: str, record: Callable[[dict[str, object]], None]
    ) -> None:
        run = self.run
        require_setup_support(run)
        assert run.intake is not None and run.copy_grant is not None and self.locations is not None
        assert run.base is not None
        base = run.base.commit
        locations = resolve_runtime(self.locations, resource, run.id)

        def check_inputs() -> None:
            worktree.verify_setup_checkout(self.root, resource, run)
            require_worktree_setup(locations, base, run.worktree_setup)

        key = graph_identity(
            [
                run.id,
                run.copy_grant.model_dump(mode="json"),
                list(run.worktree_setup),
                self.binding(str(resource)).local_generation,
                run.intake.policy_sha256,
                base,
            ]
        )
        saved = run.metrics.get("worktree_setup")
        if saved is not None:
            require(
                isinstance(saved, dict) and saved.get("key") == key,
                "Worktree setup preparation identity changed",
            )
            assert isinstance(saved, dict)
            if saved.get("state") != "succeeded":
                raise WorktreeSetupHeld(
                    "Worktree setup requires recovery. See the recorded preparation reason."
                )
        self.call(resource, action)
        check_inputs()
        if saved is not None:
            return

        def remember(state: str, exit_code: int | None = None) -> None:
            record(
                {
                    "last_preparation_stage": "worktree-setup",
                    "worktree_setup": {"key": key, "state": state, "exit_code": exit_code},
                }
            )

        remember("pending")
        result = capture_project_command(
            list(run.worktree_setup),
            resource,
            project_root=self.root,
            timeout=60,
            env=installed_launch_environment(resource),
        )
        check_inputs()
        # The same installed receiver rechecks the approved inputs in the actual copy.
        self.call(resource, action)
        log = CommandLog(
            run_id=run.id,
            stage="worktree-setup",
            exit_code=result.returncode,
            stderr=f"Worktree setup exited with code {result.returncode}.",
        )
        atomic_json(run_directory(self.root, run.id) / LOG_NAME, log.model_dump(mode="json"))
        remember("succeeded" if result.returncode == 0 else "failed", result.returncode)
        if result.returncode:
            raise WorktreeSetupHeld(
                f"Worktree setup {run.worktree_setup[0]!r} exited with code "
                f"{result.returncode}. See runs logs {run.id}.",
                log.summary(),
            )

    def _prepare_sandbox(
        self,
        resource: SandboxResource,
        record: Callable[[dict[str, object]], None] | None,
        checkpoint: Callable[[], None],
        verify_predecessor: Callable[[Run], None] | None,
    ) -> dict[str, object]:
        run, sandbox = self.run, self.sandbox
        assert run.base is not None and sandbox is not None
        require(
            run.codex_auth_file_env is None, "Remote profile cannot mount a local Codex auth file"
        )
        sandbox.verify_egress(resource)
        checkpoint()
        overlay = None
        if run.overlay_sha256 is not None:
            selected = config_location(self.root, run.config_path)
            config_bytes = run_config_bytes(selected, run)
            files = overlay_checksums(self.root, load_config(selected, config_bytes=config_bytes))
            require(graph_identity(files) == run.overlay_sha256, "Remote profile input changed")
            overlay = {}
            for name, expected in files.items():
                require(not _secret_path(name), "Remote profile contains a private path")
                data = (
                    config_bytes
                    if config_bytes is not None and name == run.config_path
                    else relative(self.root, name).read_bytes()
                )
                require(digest(data) == expected, "Remote profile input changed")
                overlay[name] = data
        runtime = None
        if run.sandbox_approval is not None:
            assert (
                self.locations is not None and run.image is not None and self._payload is not None
            )
            runtime = SandboxRuntime(
                self._payload, self.locations.installation.home.directory, run.image
            )
        with tempfile.TemporaryDirectory(prefix="factory-sandbox-input-") as temporary:
            bundle = Path(temporary) / "base.bundle"
            self._verify_preparation_base(verify_predecessor)
            base_tree = package_base(self.root, run.base.commit, bundle)
            return sandbox.prepare(
                resource,
                bundle,
                base_commit=run.base.commit,
                base_tree=base_tree,
                bundle_ref=INPUT_REF,
                config_path=run.config_path,
                binding=self.binding(WORKSPACE, resource_id=resource.id),
                checkpoint=checkpoint,
                record=record,
                overlay=overlay,
                runtime=runtime,
            )

    def binding(self, workspace: str, *, resource_id: str | None = None) -> Binding:
        return receiver_binding(
            self.run,
            workspace,
            locations=self.locations,
            project_id=Registry(self.root).project_id,
            resource_id=resource_id if self.managed or self.sandbox is not None else None,
            sandbox_worker_groups=self.sandbox_qualification is not None,
        )

    def bind(self, workspace: str, *, resource_id: str | None = None) -> None:
        binding = self.binding(workspace, resource_id=resource_id)
        if self.locations is not None and self.run.detached_approval is None:
            bind_runtime(self.locations, Path(workspace), self.run.id)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.directory / "start.json"
        if path.is_file():
            require(read_binding(self.directory) == binding, "Run binding changed")
        else:
            exclude = (
                {"local_generation", "copy_token", "terminal_authority"}
                if binding.worker_scope is None
                else {"local_generation", "copy_token"}
                if binding.local_generation is None
                else None
            )
            atomic_json(path, binding.model_dump(mode="json", exclude=exclude))

    def call(
        self,
        resource: Resource,
        action: str,
        *extra: str,
        detach: bool = False,
        checkpoint: Callable[[], None] | None = None,
    ) -> str:
        if (approval := self.run.docker_approval) is not None:
            require(isinstance(resource, Container), "Detached Docker requires its bound container")
            assert isinstance(resource, Container) and self.engine is not None
            require(
                read_binding(self.directory) == self.binding(WORKSPACE, resource_id=resource.id),
                "Detached Docker receiver binding changed",
            )
            if checkpoint is not None:
                checkpoint()
            return self.engine.call_runtime(
                resource,
                "factory.isolated_runs.receiver",
                "--detached-runtime",
                approval.runtime_sha256,
                action,
                SCRATCH,
                *extra,
                detach=detach,
            )
        if (sandbox_approval := self.run.sandbox_approval) is not None:
            from factory.isolated_runs.opensandbox_transfer import runtime_receiver_command

            require(
                self.sandbox is not None
                and isinstance(resource, SandboxResource)
                and resource.id == self.run.resource_id
                and not detach,
                "Detached OpenSandbox requires its bound resource and scoped receiver action",
            )
            assert self.sandbox is not None and isinstance(resource, SandboxResource)
            command = runtime_receiver_command(
                sandbox_approval.runtime_sha256,
                "--detached-runtime",
                sandbox_approval.runtime_sha256,
                action,
                SCRATCH,
                *extra,
                installed=True,
            )
            return self.sandbox.call(resource, command, checkpoint=checkpoint)
        if self.locations is not None:
            require(isinstance(resource, Path), "Installed receiver requires a local checkout")
            assert isinstance(resource, Path)
            binding = read_binding(self.directory)
            require(binding == self.binding(str(resource)), "Installed receiver binding changed")
            assert binding.local_generation is not None
            locations = resolve_runtime(self.locations, resource, self.run.id)
            argv = worktree.installed_receiver_command(
                locations, binding.local_generation, action, self.directory, *extra
            )
            if checkpoint is not None:
                checkpoint()
            if detach:
                with relative(self.directory, "receiver.stderr").open("ab") as errors:
                    return str(
                        subprocess.Popen(
                            argv,
                            cwd=resource,
                            env=installed_launch_environment(resource),
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=errors,
                            start_new_session=True,
                        ).pid
                    )
            return worktree.call(resource, argv, installed=True)
        argv = worktree.receiver_command(
            action, self.remote_directory, *extra, posix=not isinstance(resource, Path)
        )
        if isinstance(resource, SandboxResource):
            assert self.sandbox is not None
            return self.sandbox.call(resource, argv, checkpoint=checkpoint)
        if isinstance(resource, Path):
            return worktree.call(resource, argv, detach=detach)
        assert self.engine is not None
        if checkpoint is not None:
            checkpoint()
        return self.engine.call(resource, argv, detach=detach)

    def observe(
        self, resource: Resource, *, live: bool = False, terminal: bool = False
    ) -> Observation:
        if terminal:
            require(not live, "Terminal observation cannot request the live reader")
            result = self.run.result
            require(result is not None, "Terminal observation requires the bound result")
            assert result is not None
            request = TerminalObserveRequest(
                source=self.fact_source(resource),
                profile_id=self.run.profile_id,
                collection=self.run.collection,
                request_id=uuid4().hex,
                result_identity=result.identity,
            )
            arguments = request.model_dump_json()
            require(
                len(arguments.encode()) <= COLLECT_REQUEST_BYTES,
                "Terminal observation request exceeds its limit",
            )
            if isinstance(resource, (Container, SandboxResource)):
                return asyncio.run(self._remote_terminal_view(resource, request, arguments))
            return Observation.model_validate_json(
                self.call(resource, "observe", "terminal", arguments)
            )
        if not live or self.locations is not None:
            return Observation.model_validate_json(self.call(resource, "observe"))
        if isinstance(resource, SandboxResource):
            assert self.sandbox is not None
            status = self.sandbox.observe(resource)
        elif isinstance(resource, Path):
            argv = worktree.receiver_command("observe", self.remote_directory, read_only=True)
            status = worktree.call(resource, argv)
        else:
            assert self.engine is not None
            status = (
                self.call(resource, "observe")
                if self.run.docker_approval is not None
                else self.engine.observe(resource)
            )
        return Observation.model_validate_json(status)

    async def _remote_terminal_view(
        self, resource: Container | SandboxResource, request: TerminalObserveRequest, arguments: str
    ) -> Observation:
        seconds = time_left(LIVE_COLLECT_SECONDS)
        assert seconds is not None
        deadline = time.monotonic() + seconds
        registry = Registry(self.root)
        operation = _CollectOperation(registry.reserve_terminal_collect(request))
        try:
            self._verify_collect(resource, request, operation.permit)
            remaining = deadline - time.monotonic()
            require(remaining > 0, "Terminal observation deadline expired")
            output = _CollectOutput(operation, remaining, limit=COLLECT_HEADER_BYTES)
            async with asyncio.timeout(remaining):
                if isinstance(resource, Container):
                    assert self.engine is not None
                    argv, env = await asyncio.to_thread(
                        self.engine.observation_argv, resource, ("terminal", arguments), remaining
                    )
                    status = await pipe_receiver(output, argv, self.root, env, docker=True)
                else:
                    assert self.sandbox is not None
                    approval = self.run.sandbox_approval
                    status = await self.sandbox.execute_terminal_observe(
                        resource,
                        arguments,
                        output,
                        runtime=approval.runtime_sha256 if approval is not None else None,
                        deadline=deadline + REMOTE_REAP_SECONDS,
                        record_execution=operation.initialized(registry),
                    )
                require(status == 0, "Runtime refused the terminal observation request")
                self._verify_collect(resource, request, operation.permit)
                require(time.monotonic() < deadline, "Terminal observation deadline expired")
                return decode_collect(Observation, bytes(output.reply), COLLECT_HEADER_BYTES)
        except ObservationRetirementUnknown:
            operation.retirement_known = False
            raise
        finally:
            if operation.permit is not None and operation.retirement_known:
                registry.clear_terminal_collect(operation.permit)

    def collection_request(
        self,
        resource: Resource,
        *,
        window: ArtifactRange | None = None,
        result: Result | None = None,
        seal: str | None = None,
    ) -> CollectRequest:
        return CollectRequest(
            source=self.fact_source(resource),
            profile_id=self.run.profile_id,
            collection=self.run.collection,
            request_id=uuid4().hex,
            purpose="artifacts" if window is not None else "closure",
            window=window,
            result=result,
            seal=seal,
        )

    @asynccontextmanager
    async def collect(
        self, resource: Resource, request: CollectRequest
    ) -> AsyncIterator[CollectedFile]:
        """Prepare and open one exact output within a single monotonic deadline."""
        deadline = time.monotonic() + request.timeout
        registry = Registry(self.root)
        operation = _CollectOperation(
            registry.reserve_terminal_collect(request) if request.result is not None else None
        )
        try:
            with probe_deadline(deadline), self._collect_target(operation) as target:
                async with asyncio.timeout(time_left()):
                    receipt = await self._collect_receipt(resource, request, deadline, operation)
                    if isinstance(resource, SandboxResource):
                        assert self.sandbox is not None
                        require(
                            operation.retirement_known, "Collect output execution still has custody"
                        )
                        if operation.permit is not None:
                            operation.permit = registry.reserve_terminal_stat(operation.permit)
                        remaining = time_left()
                        assert remaining is not None
                        stat_output = _CollectOutput(operation, remaining, limit=0)
                        with target.open("xb") as stream:
                            os.fchmod(stream.fileno(), 0o600)
                            await self.sandbox.download_collect(
                                resource,
                                stream,
                                receipt.size,
                                stat_output,
                                installed=self.run.sandbox_approval is not None,
                                deadline=deadline + REMOTE_REAP_SECONDS,
                                record_execution=operation.initialized(registry),
                            )
                    async with self._verified_collect_output(
                        target, receipt, mounted=isinstance(resource, Container)
                    ) as output:
                        yield output
                        time_left()
        finally:
            # The route positively proved any submitted command retired. At this
            # point the reader, scratch and protected output contexts have exited.
            if operation.permit is not None and operation.retirement_known:
                registry.clear_terminal_collect(operation.permit)

    @asynccontextmanager
    async def _verified_collect_output(
        self, target: Path, receipt: CollectReceipt, *, mounted: bool
    ) -> AsyncIterator[CollectedFile]:
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if mounted:
                # A Runtime mount may still reference its inode. Parse only a
                # verified backing object that was never on that mount.
                protected_directory(self.directory.parent, os.geteuid(), 0o077)
                with tempfile.TemporaryDirectory(
                    prefix=".verified-collect-", dir=self.directory.parent
                ) as scratch:
                    path = Path(scratch) / COLLECT_OUTPUT
                    out = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(out, "w+b") as sealed:
                        await _verify_collect_file(stream, receipt, sealed)
                        sealed.flush()
                        os.fsync(sealed.fileno())
                        sealed.seek(0)
                        yield CollectedFile(receipt, sealed, path)
            else:
                await _verify_collect_file(stream, receipt)
                require(
                    os.path.samestat(target.lstat(), os.fstat(stream.fileno())),
                    "Collect output was replaced",
                )
                yield CollectedFile(receipt, stream, target)

    @contextmanager
    def _collect_target(self, operation: _CollectOperation) -> Iterator[Path]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        protected_directory(self.directory, os.geteuid(), 0o077)
        if self.run.target is not None:
            scratch = Path(tempfile.mkdtemp(prefix=".collect-", dir=self.directory))
            try:
                yield scratch / COLLECT_OUTPUT
            finally:
                if operation.retirement_known:
                    shutil.rmtree(scratch)
        else:
            target = self.directory / COLLECT_OUTPUT
            try:
                yield target
            finally:
                if operation.retirement_known:
                    target.unlink(missing_ok=True)

    async def _collect_receipt(
        self,
        resource: Resource,
        request: CollectRequest,
        deadline: float,
        operation: _CollectOperation,
    ) -> CollectReceipt:
        """The command owns a receiver process whose exact retirement is required."""
        binding = await asyncio.to_thread(self._verify_collect, resource, request, operation.permit)
        remaining = time_left()
        assert remaining is not None
        output = _CollectOutput(operation, remaining, limit=COLLECT_REQUEST_BYTES)
        argv_request = request.model_dump_json()
        require(
            len(argv_request.encode()) <= COLLECT_REQUEST_BYTES, "Collect request exceeds its limit"
        )
        if isinstance(resource, SandboxResource):
            assert self.sandbox is not None
            approval = self.run.sandbox_approval
            status = await self.sandbox.execute_collect(
                resource,
                argv_request,
                output,
                runtime=approval.runtime_sha256 if approval is not None else None,
                deadline=deadline + REMOTE_REAP_SECONDS,
                record_execution=operation.initialized(Registry(self.root)),
            )
        elif isinstance(resource, Container):
            assert self.engine is not None
            argv, env = await asyncio.to_thread(
                self.engine.collect_argv, resource, self.directory, argv_request, remaining
            )
            status = await pipe_receiver(output, argv, self.root, env, docker=True)
        else:
            assert binding is not None
            if self.locations is None:
                argv = worktree.receiver_command("collect", str(self.directory), argv_request)[2:]
                env = {**checkout_environment(), "PYTHONPATH": ".factory/tooling"}
            else:
                assert binding.local_generation is not None
                locations = resolve_runtime(self.locations, resource, self.run.id)
                argv = worktree.installed_receiver_command(
                    locations,
                    binding.local_generation,
                    "collect",
                    self.directory,
                    argv_request,
                    verify_origin=True,
                )
                env = installed_launch_environment(resource)
            status = await pipe_receiver(output, argv, resource, env)
        require(status == 0, "Runtime refused the bound collect request")
        receipt = decode_collect(CollectReceipt, bytes(output.reply), COLLECT_REQUEST_BYTES)
        require(
            receipt.request == request.identity and receipt.size <= request.output_limit,
            "Collect receipt differs from the request or output budget",
        )
        await asyncio.to_thread(self._verify_collect, resource, request, operation.permit)
        return receipt

    async def confirm_sandbox_command_exit(self, permit: ObserverReservation) -> bool:
        """Verify the exact inherited command under a fresh resource and source binding."""
        if (
            self.sandbox is None
            or not permit.known_single_sandbox_command
            or permit.execution_id is None
            or self.run.observer_pending != permit
        ):
            return False
        deadline = time.monotonic() + LIVE_COLLECT_SECONDS
        with probe_deadline(deadline):
            registry = Registry(self.root)
            before = await asyncio.to_thread(registry.get, self.run.id)
            if before.observer_pending != permit or before.target != self.run.target:
                return False
            resource = await asyncio.to_thread(self.reconcile)
            if not isinstance(resource, SandboxResource):
                return False
            await asyncio.to_thread(self._receiver_resource, resource, permit.source)
            if not await self.sandbox.confirm_supervised_command_exit(
                resource, permit.execution_id, deadline=deadline, wait=permit.purpose == "observe"
            ):
                return False
            if await asyncio.to_thread(self.reconcile) != resource:
                return False
            await asyncio.to_thread(self._receiver_resource, resource, permit.source)
            after = await asyncio.to_thread(registry.get, self.run.id)
            return after.observer_pending == permit and after.target == self.run.target

    async def confirm_docker_observer_exit(self, permit: ObserverReservation) -> bool:
        """Check a known foreground exec between fresh resource and source reads."""
        engine = self.engine
        if (
            engine is None
            or self.run.observer_pending != permit
            or not permit.known_single_docker_observer
            or permit.execution_id is None
            or permit.docker_command_sha256 is None
        ):
            return False
        deadline = time.monotonic() + LIVE_COLLECT_SECONDS
        with probe_deadline(deadline):
            async with asyncio.timeout(LIVE_COLLECT_SECONDS):
                registry = Registry(self.root)
                before = await asyncio.to_thread(registry.get, self.run.id)
                if (
                    before.observer_pending != permit
                    or before.docker_approval != self.run.docker_approval
                ):
                    return False
                inspection = await asyncio.to_thread(engine.observation_inspection)
                if inspection is None:
                    return False
                resource = await asyncio.to_thread(self.reconcile)
                if not isinstance(resource, Container):
                    return False
                await asyncio.to_thread(self._receiver_resource, resource, permit.source)
                if not await inspection.confirm_exit(
                    resource.id, permit.execution_id, permit.docker_command_sha256
                ):
                    return False
                if await asyncio.to_thread(self.reconcile) != resource:
                    return False
                await asyncio.to_thread(self._receiver_resource, resource, permit.source)
                if await asyncio.to_thread(engine.observation_inspection) != inspection:
                    return False
                after = await asyncio.to_thread(registry.get, self.run.id)
                return after.observer_pending == permit

    def _verify_collect(
        self,
        resource: Resource,
        request: CollectRequest | TerminalObserveRequest,
        permit: ObserverReservation | None,
    ) -> Binding | None:
        current = Registry(self.root).get(self.run.id)
        result_identity = current.result.identity if current.result is not None else None
        require(
            request.profile_id == current.profile_id
            and request.collection == current.collection
            and request.result_identity == result_identity
            and (result_identity is not None or not current.stop_reason)
            and (
                result_identity is not None
                or not isinstance(resource, (Container, SandboxResource))
                or current.observer_pending is not None
                and current.observer_pending.purpose == "observe"
                and current.observer_pending.source == request.source
                and not current.observer_pending.no_transfer_authorized
            )
            and (
                result_identity is None
                or permit is not None
                and current.observer_pending == permit
                and permit.request_identity == request.identity
            ),
            "Collect owner, terminal result or observation fence changed",
        )
        return self._receiver_resource(resource, request.source)

    def open_observation(
        self,
        resource: Resource,
        request: ObservationRequest,
        *,
        record_execution: RecordExecution | None = None,
    ) -> AbstractAsyncContextManager[ObservationSession]:
        """Open exactly one read-only receiver on the recorded, prepared resource."""

        async def execute(output: ObservationSession) -> int:
            if self.run.detached_approval is not None:
                permit = self.run.observer_pending
                if (
                    record_execution is None
                    or permit is None
                    or not permit.no_transfer_authorized
                    or permit.execution_id is not None
                    or permit.source != request.source
                ):
                    raise ObservationError("binding")
            argv = await asyncio.to_thread(self._verify_observation, resource, request)
            if isinstance(resource, Path):
                assert argv is not None
                env = (
                    installed_launch_environment(resource)
                    if self.locations is not None
                    else checkout_environment()
                )
                return await pipe_receiver(output, argv, resource, env)
            if isinstance(resource, SandboxResource):
                assert self.sandbox is not None
                approval = self.run.sandbox_approval
                return await self.sandbox.follow_observation(
                    resource,
                    request,
                    output,
                    runtime=approval.runtime_sha256 if approval else None,
                    record_execution=record_execution,
                )
            return await self._follow_docker_observation(
                resource, request, output, record_execution
            )

        return observation_session(request, execute)

    async def _follow_docker_observation(
        self,
        resource: Container,
        request: ObservationRequest,
        output: ObservationSession,
        record_execution: RecordExecution | None,
    ) -> int:
        engine = self.engine
        assert engine is not None
        permit = self.run.observer_pending
        duration = FIRST_FRAME_SECONDS + request.lease_ms / 1_000
        initialize = None
        try:
            with probe_deadline(time.monotonic() + OPEN_SECONDS):
                inspection = (
                    await asyncio.to_thread(engine.observation_inspection)
                    if record_execution is not None
                    and permit is not None
                    and permit.no_transfer_authorized
                    else None
                )
                approval = self.run.docker_approval
                if approval is not None and (
                    inspection is None or inspection.endpoint != approval.endpoint
                ):
                    raise ObservationError("binding")
                if inspection is not None and permit is not None and record_execution is not None:
                    if permit.source != request.source or permit.execution_id is not None:
                        raise ObservationError("binding")
                    argv, env, command = await asyncio.to_thread(
                        engine.bound_observation_argv,
                        resource,
                        request.arguments(),
                        duration,
                        permit.nonce,
                        inspection,
                    )

                    async def record() -> None:
                        execution, command_sha256 = await inspection.identify(resource.id, command)
                        await record_execution(execution, docker_command_sha256=command_sha256)

                    initialize = record
                else:
                    argv, env = await asyncio.to_thread(
                        engine.observation_argv, resource, request.arguments(), duration
                    )
        except DockerOwnershipError:
            raise ObservationError("binding") from None
        except DockerError:
            raise ObservationError("source") from None
        return await pipe_receiver(output, argv, self.root, env, docker=True, initialize=initialize)

    def _verify_observation(
        self, resource: Resource, request: ObservationRequest
    ) -> tuple[str, ...] | None:
        with probe_deadline(time.monotonic() + OPEN_SECONDS):
            try:
                return self._observation_argv(resource, request)
            except ObservationError:
                raise
            except FileNotFoundError:
                raise ObservationError("source") from None
            except ValueError:
                raise ObservationError("binding") from None

    def _observation_argv(
        self, resource: Resource, request: ObservationRequest
    ) -> tuple[str, ...] | None:
        binding = self._receiver_resource(resource, request.source, opening=True)
        if not isinstance(resource, Path):
            return None
        assert binding is not None
        extra = request.arguments()
        if self.locations is None:
            return worktree.source_observation_command(str(self.directory), *extra)
        assert binding.local_generation is not None
        locations = resolve_runtime(self.locations, resource, self.run.id)
        return worktree.installed_receiver_command(
            locations,
            binding.local_generation,
            "observe",
            self.directory,
            *extra,
            verify_origin=True,
        )

    def _receiver_resource(
        self, resource: Resource, source: FactSource, *, opening: bool = False
    ) -> Binding | None:
        current = Registry(self.root).get(self.run.id)
        require(
            current.reserved
            and not current.lost_resource
            and current.target == self.run.target
            and (
                not opening
                or self.run.detached_approval is None
                or current.observer_pending == self.run.observer_pending
            )
            and (current.resource_id, current.start_attempt_id, current.detached_approval)
            == (self.run.resource_id, self.run.start_attempt_id, self.run.detached_approval)
            and self.fact_source(resource) == source,
            "Observation requires the recorded source",
        )
        if isinstance(resource, SandboxResource):
            require(
                self.sandbox is not None
                and self.sandbox.project_id == source.address.factory_id
                and (resource.run_id, resource.image, resource.image_id, resource.platform)
                == (self.run.id, self.run.image, self.run.image_id, self.run.platform),
                "Observation requires the bound OpenSandbox resource",
            )
            if self.run.sandbox_approval is not None and not opening:
                assert self.locations is not None
                installed_payload(self.locations.installation, self.run)
            return None
        binding = read_binding(self.directory)
        if isinstance(resource, Container):
            require(
                self.engine is not None
                and (resource.run_id, resource.image_id) == (self.run.id, self.run.image_id)
                and binding == self.binding(WORKSPACE, resource_id=resource.id),
                "Observation requires the bound Docker resource",
            )
            return binding
        require(
            resource == self.reconcile()
            and resource.resolve(strict=True) == resource
            and binding == self.binding(str(resource)),
            "Observation requires the bound local checkout",
        )
        return binding

    def fact_source(self, resource: Resource) -> FactSource:
        """Describe the source selected by Control's existing ownership-checked route."""
        resource_id = str(resource) if isinstance(resource, Path) else resource.id
        factory_id = Registry(self.root).project_id()
        require(
            factory_id is not None
            and resource_id == self.run.resource_id
            and isinstance(resource, Path) == (self.run.mode != "container")
            and isinstance(resource, SandboxResource) == (self.run.target is not None),
            "Ledger source differs from the reserved Control resource",
        )
        assert factory_id is not None
        detached = self.run.detached_approval
        generation = (
            detached.runtime_sha256
            if detached is not None
            else launch_generation(self.locations.installation)
            if self.locations is not None
            else None
        )
        return FactSource(
            address=RunAddress(factory_id=factory_id, run_id=self.run.id),
            resource_id=resource_id,
            start_attempt_id=self.run.start_attempt_id,
            generation=generation,
        )
