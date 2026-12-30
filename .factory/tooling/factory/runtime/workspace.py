"""Select an Implement workspace before intake."""

from __future__ import annotations

import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

from factory.environment import ISOLATED_CONTROL, settings
from factory.git_environment import checkout_environment
from factory.runtime.workflow_core import graph_identity, relative, require

if TYPE_CHECKING:
    from factory.isolated_runs.binding import Binding, TerminalIntent
    from factory.locations import Installation
    from factory.runtime.contracts import Config

BRANCH_PREFIX = "worktree/factory-"


class WorkspaceSelection(TypedDict):
    mode: str
    workspace: str
    config: str
    would_create: NotRequired[bool]


def _run_git(
    root: Path, *args: str, extra_env: dict[str, str] | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in settings().items() if not key.startswith("GIT_")}
    return subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "--no-replace-objects",
            "--literal-pathspecs",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.filemode=true",
            "-c",
            "core.splitIndex=false",
            "-C",
            str(root),
            *args,
        ],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        input=stdin,
        env={**env, "GIT_NO_LAZY_FETCH": "1", **(extra_env or {})},
        check=False,
    )


def _check_git_status(result: subprocess.CompletedProcess[str]) -> None:
    require(result.returncode == 0, f"Git workspace preparation failed: {result.stderr.strip()}")


def _git(
    root: Path, *args: str, extra_env: dict[str, str] | None = None, stdin: str | None = None
) -> str:
    result = _run_git(root, *args, extra_env=extra_env, stdin=stdin)
    _check_git_status(result)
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


@dataclass(frozen=True)
class ManagedWorktreeCommit:
    base_sha: str
    sha: str
    changed_paths: frozenset[str]
    supplemental: frozenset[str] = frozenset()


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "--verify", "HEAD")


def _tree(root: Path, revision: str) -> str:
    return _git(root, "rev-parse", "--verify", f"{revision}^{{tree}}")


def _names(output: str) -> frozenset[str]:
    return frozenset(filter(None, output.split("\0")))


def _changed(root: Path, base: str, *revisions: str) -> frozenset[str]:
    return _names(
        _git(
            root,
            "diff",
            "--name-only",
            "--no-renames",
            "--ignore-submodules=none",
            "-z",
            base,
            *revisions,
            "--",
        )
    )


def worktree_inventory(
    root: Path, index_tree: str
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Verify the issued index and enumerate all untracked and ignored files."""
    entries = _git(root, "ls-files", "--cached", "--others", "-v", "-z", "--").split("\0")
    require(
        all(not item or item.startswith(("H ", "? ")) for item in entries)
        and not _git(root, "diff", "--cached", "--raw", "--no-renames", "-z", index_tree, "--"),
        "Task Worktree index differs from its issued tree",
    )
    return (
        frozenset(item[2:] for item in entries if item.startswith("H ")),
        frozenset(item[2:] for item in entries if item.startswith("? ")),
        _names(_git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")),
    )


def _checkout_ref(root: Path, binding: Binding) -> str:
    current = checkout_ref(root)
    ref = current if current and current.startswith("refs/heads/") else "HEAD"
    if binding.mode == "shared":
        expected = f"refs/heads/{binding.source_branch}" if binding.source_branch else "HEAD"
        require(ref == expected, "Managed Shared checkout ref changed")
    if binding.mode == "worktree" and binding.intake is not None:
        expected = (
            "HEAD"
            if binding.review_policy_base_sha is not None
            else f"refs/heads/{BRANCH_PREFIX}{binding.run_id}"
        )
        require(
            (root / ".git").is_file() and ref == expected,
            "Managed Worktree needs its own pinned checkout and ref",
        )
    return ref


def _supplemental(root: Path, binding: Binding) -> frozenset[str]:
    from factory.isolated_runs.worktree_input import read_supplemental

    authority = binding.terminal_authority
    require(authority is not None, "Missing submitted terminal authority")
    assert authority is not None
    for entry in authority.supplemental:
        read_supplemental(root, entry)
    names = frozenset(item.path for item in authority.supplemental)
    if names:
        require(
            not _git(root, "ls-files", "--stage", "-z", "--", *sorted(names)),
            "Supplemental Worktree input must remain outside the index",
        )
    return names


def _dirty_output_paths(
    root: Path, base: str, allowed: frozenset[str], supplemental: frozenset[str]
) -> frozenset[str]:
    from factory.isolated_runs.git_archive import untracked_outputs

    entries = _git(root, "ls-files", "-v", "-z", "--").split("\0")
    require(
        all(not item or item.startswith("H ") for item in entries),
        "Managed checkout index hides tracked files or contains conflicts",
    )
    staged = _names(_git(root, "diff", "--cached", "--name-only", "--no-renames", "-z", base, "--"))
    untracked = _names(_git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    return (
        _changed(root, base) | staged | untracked | untracked_outputs(root, allowed)
    ) - supplemental


def _add_outputs(root: Path, paths: frozenset[str], env: dict[str, str] | None = None) -> str:
    if paths:
        _git(root, "add", "--force", "--all", "--", *sorted(paths), extra_env=env)
    return _git(root, "write-tree", extra_env=env)


def _check_output_blobs(root: Path, entries: dict[str, list[str]], modes: dict[str, str]) -> None:
    if not modes:
        return
    result = _run_git(root, "hash-object", "--no-filters", "--", *modes)
    blobs = result.stdout.splitlines()
    # Git emits the preceding hashes even when a later input cannot be read.
    for (path, mode), blob in zip(modes.items(), blobs, strict=False):
        require(entries.get(path) == [mode, "blob", blob], f"Terminal output differs: {path}")
    _check_git_status(result)
    require(len(blobs) == len(modes), "Incomplete terminal output hash list")


def _check_output_bytes(root: Path, tree: str, paths: frozenset[str]) -> None:
    from factory.isolated_runs.worktree_input import _protected

    if not paths:
        return
    entries = {
        name: details.split()
        for item in _git(root, "ls-tree", "-r", "-z", tree, "--", *sorted(paths)).split("\0")
        if item
        for details, name in [item.split("\t", 1)]
    }
    modes: dict[str, str] = {}
    try:
        for path in paths:
            out = relative(root, path)
            require(
                not _protected(path) and not out.is_dir(), f"Unsupported terminal output: {path}"
            )
            if not out.exists():
                require(path not in entries, f"Terminal deletion differs: {path}")
                continue
            mode = out.stat().st_mode
            require(stat.S_ISREG(mode), f"Unsupported terminal output: {path}")
            modes[path] = "100755" if mode & stat.S_IXUSR else "100644"
    except OSError, ValueError:
        # A mismatch in an earlier file still takes precedence over a later path error.
        _check_output_blobs(root, entries, modes)
        raise
    _check_output_blobs(root, entries, modes)


def verify_managed_terminal(
    root: Path, binding: Binding, intent: TerminalIntent
) -> ManagedWorktreeCommit:
    head = _head(root)
    require(
        head == intent.commit and _checkout_ref(root, binding) == intent.ref,
        "Managed checkout HEAD differs from the authorized terminal commit",
    )
    require(_tree(root, head) == intent.tree, "Managed terminal tree differs")
    changed: frozenset[str] = frozenset()
    if head != intent.base:
        parents = _git(root, "rev-list", "--parents", "-n", "1", head).split()
        require(parents == [head, intent.base], "Managed terminal commit has an unexpected parent")
        changed = _changed(root, intent.base, head)
    require(changed == frozenset(intent.paths), "Managed terminal output inventory differs")
    supplemental = _supplemental(root, binding)
    authority = binding.terminal_authority
    assert authority is not None
    allowed = frozenset(intent.scope) - supplemental - set(authority.excluded)
    require(changed <= allowed, "Managed terminal tree contains unowned outputs")
    _check_output_bytes(root, intent.tree, allowed)
    require(
        not _dirty_output_paths(root, head, allowed, supplemental),
        "Managed candidate changed after its terminal commit",
    )
    return ManagedWorktreeCommit(intent.base, head, changed, supplemental)


def managed_worktree_commit(
    root: Path, directory: Path, binding: Binding, scope: frozenset[str]
) -> ManagedWorktreeCommit | None:
    from factory.isolated_runs.binding import read_terminal_intent

    intent = read_terminal_intent(directory, binding)
    if _head(root) == binding.base_sha:
        return None
    require(intent is not None, "Managed checkout HEAD changed before terminal authorization")
    assert intent is not None
    require(intent.scope == tuple(sorted(scope)), "Terminal output authority changed")
    return verify_managed_terminal(root, binding, intent)


def plan_managed_terminal(
    root: Path, directory: Path, binding: Binding, scope: frozenset[str], summary: str
) -> TerminalIntent:
    from factory.isolated_runs.binding import TerminalIntent, read_terminal_intent
    from factory.isolated_runs.worktree_input import _protected

    authority, base = binding.terminal_authority, binding.base_sha
    require(authority is not None and base is not None, "Missing submitted terminal authority")
    assert authority is not None and base is not None
    require(not scope or authority.accept_local_commit, "Writing requires --accept-local-commit")
    intent = read_terminal_intent(directory, binding)
    if intent is not None:
        require(
            intent.scope == tuple(sorted(scope)) and intent.summary == summary,
            "Terminal request differs from the recorded intent",
        )
        return intent
    require(_head(root) == base, "Managed checkout HEAD changed before terminal authorization")
    ref = _checkout_ref(root, binding)
    supplemental = _supplemental(root, binding)
    allowed = scope - supplemental - set(authority.excluded)
    dirty = _dirty_output_paths(root, base, allowed, supplemental)
    require(dirty <= allowed, "Managed candidate has changes outside owned output files")
    for path in dirty:
        out = relative(root, path)
        require(
            not _protected(path) and (not out.exists() or out.is_file()),
            f"Unsupported terminal output: {path}",
        )
    tree, commit = _tree(root, base), base
    changed: frozenset[str] = frozenset()
    if dirty:
        with tempfile.TemporaryDirectory(prefix="factory-terminal-index-") as tmp:
            index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            _git(root, "read-tree", base, extra_env=index)
            tree = _add_outputs(root, dirty, index)
        changed = _changed(root, base, tree)
        require(changed <= allowed, "Managed terminal tree contains unowned outputs")
    _check_output_bytes(root, tree, allowed)
    require(bool(changed) == bool(scope), "Writing run has no changes to its owned output files")
    commit_time = int(time.time()) if changed else None
    if commit_time is not None:
        body = _terminal_commit_body(binding, base, tree, commit_time)
        commit = _git(root, "hash-object", "-t", "commit", "--stdin", stdin=body)
    return TerminalIntent(
        binding_sha256=graph_identity(binding.model_dump(mode="json")),
        base=base,
        ref=ref,
        tree=tree,
        commit=commit,
        scope=tuple(sorted(scope)),
        paths=tuple(sorted(changed)),
        summary=summary,
        commit_time=commit_time,
    )


def _terminal_commit_body(binding: Binding, base: str, tree: str, timestamp: int) -> str:
    ident = f"OverFactory <archive@overfactory.invalid> {timestamp} +0000"
    return (
        f"tree {tree}\nparent {base}\nauthor {ident}\ncommitter {ident}\n\n"
        f"Accept managed candidate\n\nRun: {binding.run_id}\n"
    )


def commit_managed_candidate(
    root: Path, directory: Path, binding: Binding, intent: TerminalIntent
) -> ManagedWorktreeCommit:
    from factory.isolated_runs.binding import read_terminal_intent, record_terminal_intent

    saved = read_terminal_intent(directory, binding)
    if saved is None:
        record_terminal_intent(directory, intent)
    else:
        require(saved == intent, "Managed terminal intent changed")
    if _head(root) == intent.base and intent.commit != intent.base:
        require(_checkout_ref(root, binding) == intent.ref, "Managed checkout ref changed")
        supplemental = _supplemental(root, binding)
        authority = binding.terminal_authority
        assert authority is not None
        allowed = frozenset(intent.scope) - supplemental - set(authority.excluded)
        dirty = _dirty_output_paths(root, intent.base, allowed, supplemental)
        require(
            dirty <= allowed,
            "Managed candidate has changes outside owned output files",
        )
        _check_output_bytes(root, intent.tree, allowed)
        require(intent.commit_time is not None, "Missing timestamp for authorized terminal commit")
        assert intent.commit_time is not None
        body = _terminal_commit_body(binding, intent.base, intent.tree, intent.commit_time)
        sha = _git(root, "hash-object", "-w", "-t", "commit", "--stdin", stdin=body)
        require(sha == intent.commit, "Written Git commit differs from the terminal intent")
        _git(root, "read-tree", intent.tree)
        _git(root, "update-ref", "--no-deref", intent.ref, intent.commit, intent.base)
    return verify_managed_terminal(root, binding, intent)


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


def preview_installed_workspace(installation: Installation, root: Path) -> WorkspaceSelection:
    """Select the physical checkout without granting or creating execution state."""
    from factory.locations import resolve_project

    selected = resolve_project(installation, root)
    require(selected is not None, "Project is not attached to the selected installation")
    assert selected is not None
    require(not selected.workspace.linked, "Linked workspace requires a managed run binding")
    return WorkspaceSelection(
        mode="shared",
        workspace=selected.workspace.root.path,
        config=str(selected.installation.method / "factory.yaml"),
        would_create=False,
    )
