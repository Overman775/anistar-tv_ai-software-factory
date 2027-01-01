"""Disposable working data for registered macOS checks. Never publish the copy."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from factory.checks.command import CommandSandbox, sandbox_paths
from factory.git_environment import checkout_environment
from factory.runtime.workflow_core import relative


@dataclass(frozen=True)
class CheckWorkspace:
    source_cwd: Path
    cwd: Path
    home: Path
    writable: tuple[Path, ...]
    writable_files: tuple[Path, ...]
    local_services: bool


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


def home_identity(name: str) -> str:
    """Detect replacement and in-place edits without rereading gigabytes of SDK data."""
    digest = sha256()

    def visit(path: Path) -> None:
        info = path.lstat()
        identity = (
            str(path),
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_ctime_ns,
        )
        digest.update(repr(identity).encode())
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                visit(child)

    try:
        visit(_home_template(name))
    except OSError:
        return "unavailable"
    return digest.hexdigest()


def _prepare_home(target: Path, name: str | None) -> None:
    if name is None:
        target.mkdir()
        return
    seed = _home_template(name)
    # Clone regular files on APFS. Preserve symbolic links without copying their targets.
    subprocess.run(
        ["/bin/cp", "-cR", str(seed), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=300,
    )


def _tracked_files(root: Path) -> set[str]:
    tracked = subprocess.check_output(
        ["git", "--no-optional-locks", "ls-files", "--cached", "-z"],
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


@contextmanager
def check_workspace(
    root: Path,
    cwd: Path,
    options: CommandSandbox | None,
    inputs: Iterable[str],
    *,
    exported_files: set[str] | None = None,
) -> Iterator[CheckWorkspace | None]:
    if options is None:
        yield None
        return
    if sys.platform != "darwin":
        raise OSError("The registered command sandbox requires macOS")
    root = root.resolve(strict=True)
    source_cwd = cwd.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="factory-check-") as temp:
        area = Path(temp).resolve(strict=True)
        if area.is_relative_to(root):
            raise OSError("Check scratch must be outside the project")
        home = area / "home"
        draft = area / "project"
        writable: list[Path] = []
        writable_files: list[Path] = []
        mounts = [Path(name.casefold()) for name in sandbox_paths(options)]
        if mounts:
            pinned = set(inputs)
            for name in pinned:
                path = Path(name.casefold())
                if any(
                    path.is_relative_to(mount) or mount.is_relative_to(path) for mount in mounts
                ):
                    raise ValueError(f"Private path overlaps pinned input: {name}")
            files = _tracked_files(root) if exported_files is None else exported_files
            _materialize(root, draft, files, pinned)
            cwd = draft / source_cwd.relative_to(root)
            for name in sandbox_paths(options):
                target_path = relative(draft, name)
                if cwd.is_relative_to(target_path) or target_path.exists():
                    raise ValueError(f"Private path overlaps check inputs or cwd: {name}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
            for name in options.get("writable", []):
                folder = draft / name
                folder.mkdir()
                writable.append(folder)
            writable_files.extend(draft / name for name in options.get("writable_files", []))
        _prepare_home(home, options.get("home"))
        for name, target in options.get("home_links", {}).items():
            link = relative(draft, name)
            directory = relative(home, target)
            if not directory.is_dir():
                raise ValueError(f"Invalid private tool directory: {name}")
            link.symlink_to(directory, target_is_directory=True)
        yield CheckWorkspace(
            source_cwd,
            cwd,
            home,
            tuple(writable),
            tuple(writable_files),
            options.get("local_services", False),
        )
