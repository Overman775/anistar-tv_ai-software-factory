"""Explicit Local installation and physical checkout bindings."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from factory.git_environment import checkout_environment
from factory.paths import FACTORY_ROOT, LOCAL_ENGINE, LOCAL_METHOD, LOCAL_PROJECTS, TOOLING_ROOT
from factory.runtime.workflow_core import atomic_json, graph_identity, lock, relative, require

type LocalID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class DirectoryIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    path: str
    device: int
    inode: int

    @property
    def directory(self) -> Path:
        return Path(self.path)

    @property
    def physical_key(self) -> tuple[int, int]:
        return self.device, self.inode


def _directory(path: Path) -> DirectoryIdentity:
    require(path.is_absolute() and path.resolve() == path, f"Unsafe directory path: {path}")
    info = path.stat()
    require(path.is_dir(), f"Expected a directory: {path}")
    return DirectoryIdentity(path=str(path), device=info.st_dev, inode=info.st_ino)


@dataclass(frozen=True)
class Installation:
    home: DirectoryIdentity
    engine: Path
    method: Path
    is_source: bool

    @classmethod
    def source(cls) -> Installation:
        """The explicit checkout-local composition used by the current bootstrap/checker."""
        return cls(_directory(FACTORY_ROOT), TOOLING_ROOT, FACTORY_ROOT, True)

    @classmethod
    def installed(cls, home: Path, *, cli_file: Path) -> Installation:
        """The launcher supplies its home. Imported code must belong to that home."""
        identity = _directory(home)
        engine = _directory(home / LOCAL_ENGINE).directory
        expected = engine / "factory" / "cli.py"
        require(
            cli_file == expected and expected.resolve(strict=True) == expected,
            "Factory CLI package does not belong to the selected installation",
        )
        method = _directory(home / LOCAL_METHOD).directory
        return cls(identity, engine, method, False)

    @property
    def projects(self) -> Path:
        return self.home.directory / LOCAL_PROJECTS


class CheckoutIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    root: DirectoryIdentity
    git_dir: DirectoryIdentity
    common_dir: DirectoryIdentity

    @property
    def linked(self) -> bool:
        return self.git_dir != self.common_dir


def physical_checkout(path: Path) -> CheckoutIdentity:
    """Identify the worktree, including its Git directory for writer exclusion."""
    root = _directory(path.resolve(strict=True))
    marker = root.directory / ".git"
    require(not marker.is_symlink(), "Git checkout marker is a symlink")
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            root.path,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        ],
        env=checkout_environment(),
        capture_output=True,
        check=False,
    )
    lines = os.fsdecode(result.stdout).splitlines()
    require(result.returncode == 0 and len(lines) == 3, f"Expected a Git checkout root: {path}")
    top, git_dir, common = (Path(line) for line in lines)
    require(
        marker.exists() and top.samefile(root.directory),
        f"Expected a Git checkout root: {path}",
    )
    canonical_root = _directory(top)
    checkout = CheckoutIdentity(
        root=canonical_root, git_dir=_directory(git_dir), common_dir=_directory(common)
    )
    if checkout.linked:
        backlink = checkout.git_dir.directory / "gitdir"
        error = "Git worktree does not own its checkout marker"
        require(backlink.is_file() and not backlink.is_symlink(), error)
        target = backlink.parent / os.fsdecode(backlink.read_bytes()).rstrip("\r\n")
        require(target.is_file() and not target.is_symlink() and target.samefile(marker), error)
    require(
        _directory(canonical_root.directory) == canonical_root
        and canonical_root.physical_key == root.physical_key
        and not marker.is_symlink(),
        "Checkout changed during identification",
    )
    return checkout


class ProjectBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    local_id: LocalID
    installation: DirectoryIdentity
    checkout: CheckoutIdentity


class RuntimeBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    project: ProjectBinding
    run_id: str
    workspace: CheckoutIdentity


@dataclass(frozen=True)
class ProjectLocations:
    installation: Installation
    project: ProjectBinding
    workspace: CheckoutIdentity
    run_id: str | None = None

    @property
    def control_state(self) -> Path:
        return self.installation.projects / self.project.local_id

    @property
    def state_home(self) -> Path:
        if self.run_id is None:
            return self.control_state
        return self.control_state / "runs" / self.run_id


type CopyToken = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
COPY_TOKEN = TypeAdapter[CopyToken](CopyToken)


class CopyGrant(BaseModel):
    """An exclusion marker for one physical checkout and one durable reservation."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    checkout: CheckoutIdentity
    token: CopyToken

    def _directory(self) -> Path:
        require(
            all(
                _directory(identity.directory) == identity
                for identity in (
                    self.checkout.root,
                    self.checkout.git_dir,
                    self.checkout.common_dir,
                )
            ),
            "Physical checkout changed since reservation",
        )
        return self.checkout.git_dir.directory

    @staticmethod
    def _current(directory: Path) -> str | None:
        marker = relative(directory, "factory-copy-owner")
        if not marker.exists():
            return None
        require(marker.is_file(), "Invalid physical checkout reservation marker")
        return COPY_TOKEN.validate_json(marker.read_bytes(), strict=True)

    @staticmethod
    def _sync(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def acquire(self) -> bool:
        require(os.name == "posix", "Physical checkout reservation requires POSIX")
        directory = self._directory()
        with lock(relative(directory, "factory-copy.lock"), wait=True):
            require(_directory(directory) == self.checkout.git_dir, "Git directory changed")
            token = self._current(directory)
            if token is not None and token != self.token:
                return False
            # Publish atomically so a dead controller leaves either no marker or a full claim.
            if token is None:
                atomic_json(directory / "factory-copy-owner", self.token)
            self._sync(directory)
            return True

    def verify(self) -> None:
        require(
            self.checkout == physical_checkout(self.checkout.root.directory),
            "Physical checkout changed since reservation",
        )
        require(
            self._current(self._directory()) == self.token,
            "Physical checkout reservation is missing or has changed",
        )

    def release(self) -> None:
        """After positive reconciliation, remove only this reservation's token."""
        directory = self._directory()
        if self._current(directory) != self.token:
            return
        with lock(relative(directory, "factory-copy.lock"), wait=True):
            require(_directory(directory) == self.checkout.git_dir, "Git directory changed")
            if self._current(directory) == self.token:
                (directory / "factory-copy-owner").unlink()
                self._sync(directory)


def copy_grant(
    locations: ProjectLocations, checkout: CheckoutIdentity, reservation: str
) -> CopyGrant:
    return CopyGrant(
        checkout=checkout,
        token=graph_identity(
            [
                *locations.installation.home.physical_key,
                locations.project.local_id,
                reservation,
                *checkout.root.physical_key,
                *checkout.git_dir.physical_key,
            ]
        ),
    )


def _check_installation(installation: Installation) -> None:
    require(not installation.is_source, "Project attachment requires an installed Factory")
    require(
        _directory(installation.home.directory) == installation.home,
        "Factory installation changed",
    )


@contextmanager
def installation_lock(installation: Installation) -> Iterator[None]:
    """Serialize attachment with maintenance of this installation."""
    _check_installation(installation)
    path = installation.home.directory / "installation.lock"
    require(
        not path.is_symlink() and (not path.exists() or path.is_file()),
        "Unsafe installation lock",
    )
    with lock(path, wait=True):
        _check_installation(installation)
        yield


def _read_record(path: Path) -> bytes:
    require(path.is_file() and path.resolve() == path, f"Unsafe or missing binding: {path}")
    return path.read_bytes()


def _publish_binding(path: Path, data: object) -> None:
    # The staging directory is outside the binding inventory. An interrupted write
    # cannot leave a half-registered identity at the final path.
    with tempfile.TemporaryDirectory(prefix=".binding-", dir=path.parent.parent) as temporary:
        staged = Path(temporary) / "binding"
        staged.mkdir(mode=0o700)
        atomic_json(staged / "binding.json", data)
        staged.rename(path)


def _matches(recorded: DirectoryIdentity, actual: DirectoryIdentity) -> bool:
    return recorded.path == actual.path or recorded.physical_key == actual.physical_key


def _select_project(
    installation: DirectoryIdentity,
    checkout: CheckoutIdentity,
    bindings: Iterable[ProjectBinding],
) -> ProjectBinding | None:
    found = None
    for binding in bindings:
        require(
            binding.installation == installation, "Project binding belongs to another installation"
        )
        old = binding.checkout
        if _matches(old.root, checkout.root) or _matches(old.git_dir, checkout.git_dir):
            require(old == checkout and found is None, "Conflicting or moved checkout binding")
            found = binding
    return found


def _project_bindings(projects: Path) -> Iterator[ProjectBinding]:
    for directory in projects.iterdir():
        path = _directory(directory).directory / "binding.json"
        binding = ProjectBinding.model_validate_json(_read_record(path))
        require(
            binding.local_id == directory.name, f"Project binding ID differs from its path: {path}"
        )
        yield binding


def _project(installation: Installation, checkout: CheckoutIdentity) -> ProjectBinding | None:
    projects = installation.projects
    require(not projects.is_symlink(), "Unsafe project inventory")
    if not projects.exists():
        return None
    _directory(projects)
    return _select_project(installation.home, checkout, _project_bindings(projects))


def resolve_project(installation: Installation, root: Path) -> ProjectLocations | None:
    """Read only. Unknown copies have no state and never create history."""
    _check_installation(installation)
    checkout = physical_checkout(root)
    binding = _project(installation, checkout)
    return ProjectLocations(installation, binding, checkout) if binding is not None else None


def check_project_binding(locations: ProjectLocations) -> None:
    """Recheck inventory uniqueness for a checkout whose physical proof is held separately."""
    _check_installation(locations.installation)
    require(
        _project(locations.installation, locations.project.checkout) == locations.project,
        "Project binding changed",
    )


def attach_project(installation: Installation, root: Path) -> ProjectLocations:
    """Attach a physical checkout. Trust and write admission are separate decisions."""
    with installation_lock(installation):
        checkout = physical_checkout(root)
        binding = _project(installation, checkout)
        if binding is None:
            binding = ProjectBinding(
                local_id=uuid.uuid4().hex, installation=installation.home, checkout=checkout
            )
            installation.projects.mkdir(mode=0o700, exist_ok=True)
            _directory(installation.projects)
            require(physical_checkout(root) == checkout, "Checkout changed during attachment")
            path = installation.projects / binding.local_id
            require(not path.exists() and not path.is_symlink(), "Project identity collision")
            _publish_binding(path, binding.model_dump(mode="json"))
        return ProjectLocations(installation, binding, checkout)


def _runtime(control: ProjectLocations, root: Path, run_id: str) -> ProjectLocations:
    require(re.fullmatch(r"run-[0-9a-f]{12}", run_id), "Invalid managed run identity")
    require(control.run_id is None, "Runtime binding requires the controlling project")
    checkout = physical_checkout(root)
    controller = control.project.checkout
    require(
        checkout == controller
        or (checkout.linked and checkout.common_dir == controller.common_dir),
        "Managed workspace belongs to another Git repository",
    )
    return ProjectLocations(control.installation, control.project, checkout, run_id)


def resolve_runtime(control: ProjectLocations, root: Path, run_id: str) -> ProjectLocations:
    """Read the controller-issued binding before selecting the isolated state home."""
    current = resolve_project(control.installation, control.project.checkout.root.directory)
    require(current == control, "Controlling project binding changed")
    runtime = _runtime(control, root, run_id)
    path = runtime.state_home / "binding.json"
    recorded = RuntimeBinding.model_validate_json(_read_record(path))
    expected = RuntimeBinding(project=control.project, run_id=run_id, workspace=runtime.workspace)
    require(recorded == expected, "Managed workspace binding changed")
    return runtime


def bind_runtime(control: ProjectLocations, root: Path, run_id: str) -> ProjectLocations:
    """Called by the controller after authorizing a specific workspace and run."""
    with installation_lock(control.installation):
        current = resolve_project(control.installation, control.project.checkout.root.directory)
        require(current == control, "Controlling project binding changed")
        runtime = _runtime(control, root, run_id)
        path = runtime.state_home
        if path.exists() or path.is_symlink():
            return resolve_runtime(control, root, run_id)
        require(not path.parent.is_symlink(), "Unsafe managed run inventory")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _directory(path.parent)
        binding = RuntimeBinding(
            project=control.project, run_id=run_id, workspace=runtime.workspace
        )
        _publish_binding(path, binding.model_dump(mode="json"))
        return runtime
