"""Disposable working data for registered checks. Never publish the copy."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path

from factory.checks.command import CommandSandbox, SandboxPolicy, sandbox_paths
from factory.git_environment import checkout_environment
from factory.runtime.workflow_core import relative, snapshot


@dataclass(frozen=True)
class PrivateWorkspace:
    source_cwd: Path
    cwd: Path
    home: Path
    source_root: Path
    options: CommandSandbox

    @property
    def project(self) -> Path:
        return self.home.parent / "project"

    @property
    def writable(self) -> tuple[Path, ...]:
        return tuple(self.project / name for name in self.options.get("writable", []))

    @property
    def writable_files(self) -> tuple[Path, ...]:
        return tuple(self.project / name for name in self.options.get("writable_files", []))


@dataclass(frozen=True)
class WorktreeCopy:
    source_cwd: Path
    cwd: Path
    project: Path
    inputs: dict[str, str]

    def verify(self) -> None:
        if snapshot(self.project, list(self.inputs)) != self.inputs:
            raise ValueError("Files changed during check")


type CheckWorkspace = PrivateWorkspace | WorktreeCopy


def needs_worktree_copy(root: Path) -> bool:
    from factory.database.sqlite.adapter import project_store

    selection = project_store(root)
    return selection is not None and selection.workspace != selection.project.checkout


def _home_template(name: str) -> Path:
    seed = Path.home() / ".factory" / "check-homes" / name
    if (
        sys.platform != "darwin"
        or seed.resolve() != seed
        or not seed.is_dir()
        or seed.stat().st_uid != os.geteuid()
        or seed.stat().st_mode & 0o022
    ):
        raise OSError(f"Expected a private, owner-provisioned check home: {seed}")
    return seed


def _file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=65_536)
def _file_digest(path: str, version: tuple[int, ...]) -> bytes:
    """Reuse only file bytes' digests. Each decision still observes the entire tree."""
    if sys.platform != "darwin":
        raise OSError("The registered command sandbox requires macOS")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW_ANY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or _file_version(info) != version:
            raise OSError(f"Check home file changed before reading: {path}")
        result = file_digest(stream, "sha256").digest()
        if _file_version(os.fstat(fd)) != version:
            raise OSError(f"Check home file changed while reading: {path}")
        return result


def _inspect_home(name: str) -> tuple[Path, str]:
    """A ctime change requires rehashing, but alone does not change the toolchain."""
    seed = _home_template(name)
    digest = sha256()

    def visit(path: str, info: os.stat_result) -> None:
        identity = (
            path,
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_uid,
            info.st_gid,
            info.st_nlink,
            info.st_flags if sys.platform == "darwin" else None,
            info.st_size,
            info.st_mtime_ns,
        )
        digest.update(repr(identity).encode())
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                for child in sorted(entries, key=lambda entry: entry.name):
                    visit(child.path, child.stat(follow_symlinks=False))
        elif stat.S_ISLNK(info.st_mode):
            digest.update(repr(os.readlink(path)).encode())
        elif stat.S_ISREG(info.st_mode):
            digest.update(_file_digest(path, _file_version(info)))
        else:
            raise OSError(f"Unsupported check home entry: {path}")

    visit(str(seed), seed.lstat())
    return seed, digest.hexdigest()


def home_identity(name: str) -> str:
    # Verify and Review need a recordable intent even when preparation will fail.
    try:
        return _inspect_home(name)[1]
    except OSError:
        return "unavailable"


def _prepare_home(target: Path, name: str | None) -> None:
    if name is None:
        target.mkdir()
        return
    seed, _ = _inspect_home(name)
    # Clone regular files on APFS. Preserve symbolic links without copying their targets.
    subprocess.run(
        ["/bin/cp", "-cR", str(seed), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=300,
    )


def _project_files(root: Path, *, untracked: bool = False) -> set[str]:
    tracked = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "ls-files",
            "--cached",
            *(["--others"] if untracked else []),
            "-z",
        ],
        cwd=root,
        env=checkout_environment(),
        stderr=subprocess.PIPE,
        timeout=30,
    )
    return {os.fsdecode(entry) for entry in tracked.split(b"\0") if entry}


def _materialize(root: Path, draft: Path, files: set[str], pinned: set[str]) -> None:
    """Use working bytes, including uncommitted changes and explicitly pinned new files."""
    draft.mkdir()
    for name in sorted(files | pinned):
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError(f"Invalid check input: {name}")
        if any(part.lower() in {".git", ".factory"} for part in path.parts):
            if name in pinned:
                raise ValueError(f"Cannot omit protected check input: {name}")
            continue
        source = root / path
        dest = draft / path
        if source.is_symlink():
            link = source.readlink()
            if (
                link.is_absolute()
                or not source.resolve().is_relative_to(root)
                or source.parent.resolve() != source.parent
            ):
                raise ValueError(f"Unsupported check input link: {name}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(link)
            continue
        source = relative(root, name)
        if not source.exists():
            continue
        if not source.is_file():
            raise ValueError(f"Expected a regular check input: {name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)


def _refresh_input_mtime(draft: Path, paths: list[str], pinned: set[str]) -> None:
    # Set the copy time before command start, without a write grant for the child.
    stamp = time.time_ns()
    for name in paths:
        target = relative(draft, name)
        if name not in pinned or not target.is_file():
            raise ValueError(f"Expected a pinned regular input: {name}")
        os.utime(target, ns=(target.stat().st_atime_ns, stamp), follow_symlinks=False)


@contextmanager
def check_workspace(
    root: Path,
    cwd: Path,
    options: SandboxPolicy | None,
    inputs: Iterable[str],
    *,
    exported_files: set[str] | None = None,
) -> Iterator[CheckWorkspace | None]:
    if options is None or (options == "trusted-local" and not needs_worktree_copy(root)):
        yield None
        return
    if options != "trusted-local" and sys.platform != "darwin":
        raise OSError("The registered command sandbox requires macOS")
    root = root.resolve(strict=True)
    source_cwd = cwd.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="factory-check-") as temp:
        area = Path(temp).resolve(strict=True)
        if area.is_relative_to(root):
            raise OSError("Check scratch must be outside the project")
        draft = area / "project"
        if options == "trusted-local":
            # Worktree integration accounts for every file, including ignored
            # files. Include previous tasks' additions and supplemental inputs.
            pinned = set(inputs)
            before = snapshot(root, sorted(pinned))
            files = (
                _project_files(root, untracked=True) if exported_files is None else exported_files
            )
            _materialize(root, draft, files, pinned)
            view = WorktreeCopy(source_cwd, draft / source_cwd.relative_to(root), draft, before)
            view.verify()
            yield view
            return
        home = area / "home"
        mounts = [Path(name.casefold()) for name in sandbox_paths(options)]
        refresh = options.get("refresh_input_mtime", [])
        if mounts or refresh:
            pinned = set(inputs)
            for name in pinned:
                path = Path(name.casefold())
                if any(
                    path.is_relative_to(mount) or mount.is_relative_to(path) for mount in mounts
                ):
                    raise ValueError(f"Private path overlaps pinned input: {name}")
            files = _project_files(root) if exported_files is None else exported_files
            _materialize(root, draft, files, pinned)
            _refresh_input_mtime(draft, refresh, pinned)
            cwd = draft / source_cwd.relative_to(root)
            for name in sandbox_paths(options):
                target_path = relative(draft, name)
                if cwd.is_relative_to(target_path) or target_path.exists():
                    raise ValueError(f"Private path overlaps check inputs or cwd: {name}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
            for name in options.get("writable", []):
                (draft / name).mkdir()
        _prepare_home(home, options.get("home"))
        for name, target in options.get("home_links", {}).items():
            link = relative(draft, name)
            directory = relative(home, target)
            if not directory.is_dir():
                raise ValueError(f"Invalid private tool directory: {name}")
            link.symlink_to(directory, target_is_directory=True)
        yield PrivateWorkspace(source_cwd, cwd, home, root, deepcopy(options))
