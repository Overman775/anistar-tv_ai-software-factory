"""Compare two pinned local candidates by replaying their Git patches in scratch space."""

import base64
import ntpath
import os
import subprocess
import tempfile
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.review import local_snapshot, selection
from factory.review.local_snapshot import Blob
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.diff import parse_diff
from factory.review.protocol.shapes import LocalFile, LocalFileSides, LocalSnapshot
from factory.review.review_policy import git
from factory.runtime.workflow_core import graph_identity, require

_SNAPSHOT = TypeAdapter[LocalSnapshot](LocalSnapshot)


def _safe_path(name: str) -> bool:
    parts = name.split("/")
    return (
        valid_scope_path(name)
        and name != "."
        and "\0" not in name
        and Path(name).parts == tuple(parts)
        and all(part.casefold() != ".git" for part in parts)
        and (os.name != "nt" or not ntpath.isreserved(name))
    )


def _identity(blob: Blob | None) -> LocalFile | None:
    return blob.identity() if blob is not None else None


def _write(tree: Path, name: str, blob: Blob | None) -> None:
    if blob is None:
        return
    path = tree / name
    require(
        not os.path.lexists(path)
        and not any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(tree)),
        f"Conflicting scratch path: {name}",
    )
    blob.write(path)


def permitted_snapshot(
    snapshot: LocalSnapshot, permits: Callable[[str], bool]
) -> LocalSnapshot | None:
    if "selection" not in snapshot:
        return None
    visible = set(selection.visible_paths(snapshot["selection"]))
    if not visible or not all(permits(path) for path in visible):
        return None
    observed = {
        name: identity
        for name, identity in snapshot["observed"].items()
        if permits(name) and (name in visible or name not in snapshot["files"])
    }
    basis = {
        "workspace": snapshot["workspace"],
        "base_sha": snapshot["base_sha"],
        "head_sha": snapshot["head_sha"],
        "diff_sha256": snapshot["diff_sha256"],
        "files": {
            name: identity for name, identity in snapshot["files"].items() if name in visible
        },
    }
    if start := snapshot.get("improvement_start"):
        basis["improvement_start"] = {
            **start,
            "files": {name: start["files"][name] for name in observed},
        }
    return _SNAPSHOT.validate_python(
        {
            **basis,
            "id": graph_identity(basis),
            "diff_base64": snapshot["diff_base64"],
            "observed": observed,
            "entire_checkout": snapshot["entire_checkout"],
        }
    )


def _checked_patch(snapshot: LocalSnapshot) -> bytes:
    basis = {
        key: value
        for key, value in snapshot.items()
        if key not in {"id", "diff_base64", "observed", "entire_checkout"}
    }
    require(snapshot["id"] == graph_identity(basis), "Local snapshot identity mismatch")
    require(all(_safe_path(name) for name in snapshot["observed"]), "Invalid local scope")
    files = snapshot["files"]
    require(
        files
        and all(
            name in snapshot["observed"]
            and snapshot["observed"][name] == sides["new"]
            and sides["old"] != sides["new"]
            for name, sides in files.items()
        ),
        "Local snapshot scope or file observations differ",
    )
    raw = base64.b64decode(snapshot["diff_base64"], validate=True)
    require(sha256(raw).hexdigest() == snapshot["diff_sha256"], "Local diff digest mismatch")
    diff = parse_diff(raw.decode("utf-8", errors="replace"))
    require(diff["paths"] == sorted(files), "Local diff paths differ from the snapshot")
    return raw


def _apply(folder: Path, raw: bytes) -> None:
    # Prevent repository discovery or inherited Git paths from escaping scratch.
    require(os.pathsep not in str(folder), "Cannot isolate Git in the scratch directory")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = str(folder)
    subprocess.run(
        ["git", "--no-optional-locks", "apply", "--whitespace=nowarn", "-"],
        cwd=folder / "new",
        env=env,
        input=raw,
        capture_output=True,
        check=True,
    )


def _replay(
    folder: Path, snapshot: LocalSnapshot, raw: bytes, base: dict[str, Blob]
) -> dict[str, Blob | None]:
    old, new = folder / "old", folder / "new"
    old.mkdir(parents=True)
    new.mkdir()
    for name, sides in sorted(snapshot["files"].items()):
        original = base.get(name)
        require(_identity(original) == sides["old"], f"Local base bytes differ: {name}")
        _write(old, name, original)
        _write(new, name, original)
    if raw:
        _apply(folder, raw)
    # A canonical round trip rejects undeclared patch effects and partial replay.
    require(local_snapshot._patch(folder) == raw, "Local patch replay differs")
    files = {name: local_snapshot.current_blob(new, name) for name in snapshot["files"]}
    require(
        all(
            _identity(files.get(name, base.get(name))) == identity
            for name, identity in snapshot["observed"].items()
        ),
        "Replayed candidate differs from its pinned file hashes",
    )
    return files


def candidate_delta(
    root: Path, previous: LocalSnapshot, current: LocalSnapshot
) -> dict[str, Any] | None:
    """Return a binary-capable delta, or None when the pinned comparison is unavailable."""
    try:
        previous, current = _SNAPSHOT.validate_python(previous), _SNAPSHOT.validate_python(current)
        root = root.resolve()
        base_sha = current["base_sha"]
        require(
            str(root) == previous["workspace"] == current["workspace"]
            and previous["base_sha"] == base_sha
            and previous.get("improvement_start") == current.get("improvement_start")
            and previous["entire_checkout"] == current["entire_checkout"]
            and (
                current["entire_checkout"]
                or previous["observed"].keys() == current["observed"].keys()
            ),
            "Local snapshots use different workspaces, bases or scopes",
        )
        previous_raw, current_raw = _checked_patch(previous), _checked_patch(current)
        require(
            git(root, "rev-parse", "--verify", f"{base_sha}^{{commit}}").decode().strip()
            == base_sha,
            "Accepted local base is unavailable",
        )
        paths = sorted(previous["observed"].keys() | current["observed"].keys())
        if start := current.get("improvement_start"):
            require(start["files"].keys() == set(paths), "Incomplete self-improvement inputs")
            base = {
                name: local_snapshot.saved_blob(root, start, name)
                for name in paths
                if start["files"][name] is not None
            }
        else:
            base = {
                name: Blob(mode, git(root, "cat-file", "blob", oid))
                for name, (mode, oid) in local_snapshot._base_tree(root, base_sha, paths).items()
            }
        files: dict[str, LocalFileSides] = {}
        with tempfile.TemporaryDirectory(prefix="factory-recheck-") as temporary:
            folder = Path(temporary).resolve()
            before = _replay(folder / "previous", previous, previous_raw, base)
            after = _replay(folder / "current", current, current_raw, base)
            old, new = folder / "old", folder / "new"
            old.mkdir()
            new.mkdir()
            for name in paths:
                left, right = before.get(name, base.get(name)), after.get(name, base.get(name))
                if left != right:
                    files[name] = {"old": _identity(left), "new": _identity(right)}
                    _write(old, name, left)
                    _write(new, name, right)
            raw = local_snapshot._patch(folder) if files else b""
        diff = raw.decode("utf-8", errors="replace")
        require(parse_diff(diff)["paths"] == sorted(files), "Candidate delta scope differs")
    except OSError, ValueError, subprocess.CalledProcessError:
        return None
    return {
        "from_snapshot": previous["id"],
        "to_snapshot": current["id"],
        "scope_files": sorted(files),
        "diff": diff,
        "diff_sha256": sha256(raw).hexdigest(),
        "diff_base64": base64.b64encode(raw).decode("ascii"),
        "candidate_files": files,
    }
