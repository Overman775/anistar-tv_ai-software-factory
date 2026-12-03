"""Select an Implement workspace before intake."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

from factory.environment import ISOLATED_CONTROL, settings
from factory.git_environment import checkout_environment
from factory.runtime.workflow_core import require

if TYPE_CHECKING:
    from factory.runtime.contracts import Config

BRANCH_PREFIX = "worktree/factory-"


class WorkspaceSelection(TypedDict):
    mode: str
    workspace: str
    config: str
    would_create: NotRequired[bool]


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in settings().items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, env=env, check=False
    )
    require(result.returncode == 0, f"Git workspace preparation failed: {result.stderr.strip()}")
    return result.stdout.rstrip("\r\n")


def checkout_ref(root: Path) -> str | None:
    """Identify the current branch, or the immutable commit of a detached checkout."""
    if not any((parent / ".git").exists() for parent in (root, *root.parents)):
        return None
    branch = _git(root, "branch", "--show-current")
    return "refs/heads/" + branch if branch else _git(root, "rev-parse", "--verify", "HEAD")


def accepted_commit(root: Path) -> str:
    require(
        not _git(root, "status", "--porcelain", "--untracked-files=normal"),
        "Commit accepted work before closing the isolated run",
    )
    return _git(root, "rev-parse", "--verify", "HEAD")


def controlling_checkout(root: Path) -> Path:
    """Return the primary Git worktree that owns shared project coordination state."""
    root = root.resolve()
    if not (root / ".git").is_file():
        return root
    gitdir, common = _git_directories(root)
    if gitdir == common:
        return root
    result = subprocess.run(
        ["git", "--no-optional-locks", "worktree", "list", "--porcelain", "-z"],
        cwd=root,
        env=checkout_environment(),
        check=False,
        capture_output=True,
    )
    require(result.returncode == 0, "Unable to locate the controlling Code Review checkout")
    first = result.stdout.split(b"\0\0", 1)[0].split(b"\0")
    require(first[0].startswith(b"worktree "), "Cannot read Git worktree inventory")
    main = Path(first[0].removeprefix(b"worktree ").decode()).resolve()
    if not (main / ".git").exists():
        # Git lists the metadata directory itself for an externally placed gitdir.
        configured = settings().get("FACTORY_CONTROL_CHECKOUT")
        require(
            bool(configured),
            "Set FACTORY_CONTROL_CHECKOUT to the primary working tree for this Git layout",
        )
        assert configured is not None
        main = Path(configured).resolve()
    require(
        (main / ".git").exists() and _git_directories(main) == (common, common),
        "The controlling checkout does not own this Git repository",
    )
    return main


def runtime_checkout(root: Path) -> Path:
    """Select the checkout whose Review and project checks own runtime state."""
    control = settings().get(ISOLATED_CONTROL)
    if control is None:
        return controlling_checkout(root)
    from factory.isolated_runs.binding import read_binding

    root = root.resolve()
    require(
        Path(read_binding(Path(control)).workspace).resolve() == root,
        "Workspace differs from the isolated run binding",
    )
    return root


def _git_directories(root: Path) -> tuple[Path, Path]:
    gitdir, common = _git(
        root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    ).splitlines()
    return Path(gitdir).resolve(), Path(common).resolve()


def check_workspace(root: Path, config: Config) -> None:
    from factory.isolated_runs.binding import managed_workspace

    if managed_workspace(root, config["_path"]) is not None:
        return
    require(
        config["execution"].get("workspace", "shared") == "shared",
        "Submit an isolated run using runs submit from the controlling checkout",
    )


def prepare_workspace(
    root: Path,
    config: Config,
    *,
    dry_run: bool = False,
) -> WorkspaceSelection:
    from factory.isolated_runs.binding import managed_workspace

    managed = managed_workspace(root, config["_path"])
    check_workspace(root, config)
    mode = managed or "shared"
    selected = WorkspaceSelection(mode=mode, workspace=str(root), config=config["_path"])
    if dry_run:
        selected["would_create"] = False
    return selected
