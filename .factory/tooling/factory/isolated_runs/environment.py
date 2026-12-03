"""The host's checked address of a Docker or worktree environment."""

from collections.abc import Callable
from pathlib import Path

from factory.isolated_runs import worktree
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.docker import Container, DockerAdapter
from factory.isolated_runs.project import run_directory
from factory.isolated_runs.receiver import Observation
from factory.runtime.workflow_core import atomic_json, require

type Resource = Container | Path


class Environment:
    def __init__(self, root: Path, run: Run):
        self.root = root
        self.run = run
        self.directory = run_directory(root, run.id) / "receiver"
        self.engine = (
            DockerAdapter(
                root,
                credential_names=run.credential_names,
                codex_auth_file_env=run.codex_auth_file_env,
            )
            if run.mode == "container"
            else None
        )

    @property
    def remote_directory(self) -> str:
        return "/factory-run" if self.engine is not None else str(self.directory)

    def reconcile(self) -> Resource | None:
        run = self.run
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

    def create(self) -> Resource:
        if self.engine is None:
            return worktree.create(self.root, self.run)
        require(self.run.image, "Run needs a pinned Docker image reference")
        assert self.run.image is not None
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.engine.create(self.run.id, self.run.image, self.directory)

    def prepare(
        self, resource: Resource, *, record: Callable[[dict[str, object]], None] | None = None
    ) -> dict[str, object]:
        run = self.run
        require(run.base is not None, "Run needs a pinned base")
        assert run.base is not None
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

    def bind(self, workspace: str) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        binding = Binding(
            run_id=self.run.id,
            workspace=workspace,
            config_path=self.run.config_path,
            task=self.run.request.task,
            mode=self.run.mode,
            overlay_sha256=self.run.overlay_sha256,
            source_branch=self.run.source_branch,
        )
        path = self.directory / "start.json"
        if path.is_file():
            require(
                Binding.model_validate_json(path.read_bytes()) == binding, "Run binding changed"
            )
        else:
            atomic_json(path, binding.model_dump(mode="json"))

    def call(self, resource: Resource, action: str, *extra: str, detach: bool = False) -> str:
        argv = worktree.receiver_command(action, self.remote_directory, *extra)
        if isinstance(resource, Path):
            return worktree.call(resource, argv, detach=detach)
        assert self.engine is not None
        return self.engine.call(resource, argv, detach=detach)

    def observe(self, resource: Resource) -> Observation:
        return Observation.model_validate_json(self.call(resource, "observe"))
