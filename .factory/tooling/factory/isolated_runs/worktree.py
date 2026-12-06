"""Prepare and address a run-owned Git worktree."""

import os
import subprocess
import time
from pathlib import Path

from factory.git_environment import checkout_environment
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.probe_deadline import time_left
from factory.isolated_runs.project import LAUNCHER, git
from factory.runtime.workflow_core import Invalid, require
from factory.runtime.workspace import BRANCH_PREFIX


class WorktreeOwnershipError(Invalid):
    """The linked checkout does not match the run's registered worktree."""


def location(root: Path, run: Run) -> Path:
    return root.with_name(f"{root.name}-factory-{run.id}")


def _branch(run: Run) -> str:
    return f"{BRANCH_PREFIX}{run.id}"


def _common(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def writable_git_paths(root: Path) -> tuple[Path, ...]:
    common = _common(root)
    worktree_git = Path(git(root, "rev-parse", "--absolute-git-dir")).resolve()
    require(worktree_git.parent == common / "worktrees", "Need the linked worktree Git index")
    namespace = Path(BRANCH_PREFIX).parent
    paths = (
        worktree_git,
        common / "objects",
        common / "refs/heads" / namespace,
        common / "logs/refs/heads" / namespace,
    )
    return tuple(path for path in paths if path.is_dir())


def inspect(root: Path, run: Run) -> Path | None:
    path = location(root, run)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        matches = (
            not path.is_symlink()
            and path.is_dir()
            and (path / ".git").is_file()
            and not (path / ".git").is_symlink()
            and _common(root) == _common(path)
            and git(path, "branch", "--show-current") == _branch(run)
            and Path(git(path, "rev-parse", "--show-toplevel")).resolve() == path
        )
    except Invalid as exc:
        raise WorktreeOwnershipError(f"Worktree identity mismatch: {path}") from exc
    if not matches:
        raise WorktreeOwnershipError(f"Worktree identity mismatch: {path}")
    return path


def create(root: Path, run: Run) -> Path:
    require(run.base is not None, "Run needs a pinned base")
    assert run.base is not None
    if existing := inspect(root, run):
        require(git(existing, "rev-parse", "HEAD") == run.base.commit, "Worktree base mismatch")
        return existing
    path = location(root, run)
    git(root, "worktree", "add", "-b", _branch(run), "--", str(path), run.base.commit)
    result = inspect(root, run)
    assert result is not None
    return result


def call(root: Path, argv: tuple[str, ...], *, detach: bool = False) -> str:
    if detach:
        process = subprocess.Popen(
            argv,
            cwd=root,
            env=checkout_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return str(process.pid)
    process_result = subprocess.run(
        argv,
        cwd=root,
        env=checkout_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=time_left(),
    )
    require(
        process_result.returncode == 0,
        f"Worktree {argv[0]} failed: {process_result.stderr.strip() or process_result.stdout.strip()}",
    )
    return process_result.stdout


def prepare(root: Path, profile_check: tuple[str, ...]) -> dict[str, object]:
    venv = root / ".factory/.venv"
    setup_seconds = None
    if not venv.exists() and not venv.is_symlink():
        began = time.monotonic()
        call(root, (LAUNCHER, "setup"))
        setup_seconds = time.monotonic() - began
    began = time.monotonic()
    call(root, (LAUNCHER, "help", "--json"))
    environment_check_seconds = time.monotonic() - began
    began = time.monotonic()
    call(root, profile_check)
    return {
        "setup_seconds": setup_seconds,
        "environment_check_seconds": environment_check_seconds,
        "profile_check_seconds": time.monotonic() - began,
    }


def receiver_command(
    action: str, path: str, *extra: str, posix: bool = False, read_only: bool = False
) -> tuple[str, ...]:
    python = (
        ".factory/.venv/Scripts/python.exe"
        if os.name == "nt" and not posix
        else ".factory/.venv/bin/python"
    )
    return (
        "/usr/bin/env",
        "PYTHONPATH=.factory/tooling",
        python,
        *(("-B",) if read_only else ()),
        "-m",
        "factory.isolated_runs.receiver",
        action,
        path,
        *extra,
    )
