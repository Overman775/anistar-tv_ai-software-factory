"""The host's checked address of an isolated environment."""

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs import worktree
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.docker import SCRATCH, WORKSPACE, Container, DockerAdapter
from factory.isolated_runs.git_archive import (
    INPUT_REF,
    _secret_path,
    package_base,
    restore_git_archive,
)
from factory.isolated_runs.hosts import ConnectionMaterial, HostTarget, connection_material
from factory.isolated_runs.opensandbox_contracts import OpenSandboxOwnershipError, SandboxResource
from factory.isolated_runs.project import config_location, overlay_checksums, run_directory
from factory.isolated_runs.receiver import Observation
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import atomic_json, digest, graph_identity, relative, require

type Resource = Container | Path | SandboxResource

if TYPE_CHECKING:
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter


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
        self.directory = run_directory(root, run.id) / "receiver"
        self.sandbox: OpenSandboxAdapter | None = None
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
        self.engine = (
            DockerAdapter(
                root,
                credential_names=run.credential_names,
                codex_auth_file_env=run.codex_auth_file_env,
            )
            if run.mode == "container" and run.target is None
            else None
        )

    @property
    def remote_directory(self) -> str:
        return (
            SCRATCH if self.engine is not None or self.sandbox is not None else str(self.directory)
        )

    def reconcile(self) -> Resource | None:
        run = self.run
        if run.lost_resource:
            return None
        if run.target and self.sandbox is None:
            return None
        if self.sandbox is not None:
            return self._reconcile_sandbox()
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
                    run.cleanup_requested and not self.engine.find(run.id),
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
            if run.cleanup_requested or run.operation == "cleanup" and run.archive_sha256:
                return None
            raise SandboxLost("The selected server confirmed that the sandbox was lost")
        found = sandbox.find(run.id)
        if len(found) > 1 or found and not run.create_intent:
            raise OpenSandboxOwnershipError("OpenSandbox ownership needs reconciliation")
        return found[0] if found else None

    def create(self) -> Resource:
        if self.sandbox is not None:
            assert self.run.image is not None
            return self.sandbox.create(self.run.id, self.run.image)
        if self.engine is None:
            return worktree.create(self.root, self.run)
        require(self.run.image, "Run needs a pinned Docker image reference")
        assert self.run.image is not None
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.engine.create(self.run.id, self.run.image, self.directory)

    def prepare(
        self,
        resource: Resource,
        *,
        record: Callable[[dict[str, object]], None] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        run = self.run
        require(run.base is not None, "Run needs a pinned base")
        assert run.base is not None
        if isinstance(resource, SandboxResource):
            require(checkpoint is not None, "OpenSandbox preparation needs a controller checkpoint")
            assert checkpoint is not None
            return self._prepare_sandbox(resource, record, checkpoint)
        if isinstance(resource, Path):
            result = worktree.prepare(
                resource, worktree.receiver_command("prepare-worktree", run.config_path)
            )
            if record is not None:
                record({**result, "last_preparation_stage": "profile-check"})
            workspace = str(resource)
        else:
            assert self.engine is not None
            command = worktree.receiver_command("preflight", run.config_path)
            if run.overlay_sha256 is not None:
                command = (*command, run.overlay_sha256)
            result = self.engine.prepare(
                resource, run.base.commit, run.config_path, profile_check=command, record=record
            )
            workspace = "/workspace"
        self.bind(workspace)
        return result

    def _prepare_sandbox(
        self,
        resource: SandboxResource,
        record: Callable[[dict[str, object]], None] | None,
        checkpoint: Callable[[], None],
    ) -> dict[str, object]:
        run, sandbox = self.run, self.sandbox
        assert run.base is not None and sandbox is not None
        require(
            run.codex_auth_file_env is None, "Remote profile cannot mount a local Codex auth file"
        )
        sandbox.verify_egress(resource)
        checkpoint()
        if run.predecessor is not None:
            from factory.isolated_runs.history import checked_archive

            parent = Registry(self.root).get(run.predecessor)
            require(parent.archive, "Predecessor has no archived result")
            assert parent.archive is not None
            with checked_archive(relative(self.root, parent.archive), parent.id, run=parent) as (
                archive,
                copy,
            ):
                require(
                    archive.git is not None and archive.git.accepted_sha == run.base.commit,
                    "Archived predecessor differs from the pinned base",
                )
                assert archive.git is not None
                restore_git_archive(self.root, parent.id, copy, archive.git)
        overlay = None
        if run.overlay_sha256 is not None:
            selected = config_location(self.root, run.config_path)
            files = overlay_checksums(self.root, load_config(selected))
            require(graph_identity(files) == run.overlay_sha256, "Remote profile input changed")
            overlay = {}
            for name, expected in files.items():
                require(not _secret_path(name), "Remote profile contains a private path")
                data = relative(self.root, name).read_bytes()
                require(digest(data) == expected, "Remote profile input changed")
                overlay[name] = data
        with tempfile.TemporaryDirectory(prefix="factory-sandbox-input-") as temporary:
            bundle = Path(temporary) / "base.bundle"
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
            )

    def binding(self, workspace: str, *, resource_id: str | None = None) -> Binding:
        return Binding(
            run_id=self.run.id,
            workspace=workspace,
            config_path=self.run.config_path,
            task=self.run.request.task,
            mode=self.run.mode,
            overlay_sha256=self.run.overlay_sha256,
            source_branch=self.run.source_branch,
            resource_id=resource_id,
        )

    def bind(self, workspace: str) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        binding = self.binding(workspace)
        path = self.directory / "start.json"
        if path.is_file():
            require(
                Binding.model_validate_json(path.read_bytes()) == binding, "Run binding changed"
            )
        else:
            atomic_json(path, binding.model_dump(mode="json"))

    def call(
        self,
        resource: Resource,
        action: str,
        *extra: str,
        detach: bool = False,
        checkpoint: Callable[[], None] | None = None,
    ) -> str:
        argv = worktree.receiver_command(
            action, self.remote_directory, *extra, posix=isinstance(resource, SandboxResource)
        )
        if isinstance(resource, SandboxResource):
            assert self.sandbox is not None
            return self.sandbox.call(resource, argv, checkpoint=checkpoint)
        if isinstance(resource, Path):
            return worktree.call(resource, argv, detach=detach)
        assert self.engine is not None
        return self.engine.call(resource, argv, detach=detach)

    def observe(self, resource: Resource, *, live: bool = False) -> Observation:
        if not live:
            return Observation.model_validate_json(self.call(resource, "observe"))
        if isinstance(resource, SandboxResource):
            assert self.sandbox is not None
            status = self.sandbox.observe(resource)
        elif isinstance(resource, Path):
            argv = worktree.receiver_command("observe", self.remote_directory, read_only=True)
            status = worktree.call(resource, argv)
        else:
            assert self.engine is not None
            status = self.engine.observe(resource)
        return Observation.model_validate_json(status)
