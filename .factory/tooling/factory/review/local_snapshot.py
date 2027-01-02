"""Capture a local change against Git or an approved self-improvement start."""

import base64
import hashlib
import os
import re
import stat
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import cast

from factory import file_reader
from factory.database.sqlite.adapter import storage_file
from factory.git_environment import checkout_environment
from factory.review import selection
from factory.review.path_policy import PathPolicy
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.diff import BINARY_NOTICE, parse_diff
from factory.review.protocol.shapes import (
    ImprovementStart,
    LocalFile,
    LocalFileMode,
    LocalFileSides,
    LocalSnapshot,
    LocalSnapshotBasis,
    SelectedOperation,
)
from factory.review.review_policy import git as _git
from factory.runtime.workflow_core import graph_identity, relative, require
from factory.runtime.workspace import ManagedWorktreeCommit

_HEADER = re.compile(
    rb'diff --git (?P<quote>"?)a/(?:old|new)/(?P<path>.*)(?P=quote) '
    rb"(?P=quote)b/(?:old|new)/(?P=path)(?P=quote)"
)


@dataclass(frozen=True)
class Blob:
    mode: LocalFileMode
    content: bytes

    def identity(self) -> LocalFile:
        return {"mode": self.mode, "sha256": sha256(self.content).hexdigest()}

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.mode == "120000":
            path.symlink_to(os.fsdecode(self.content))
        else:
            path.write_bytes(self.content)
            path.chmod(0o755 if self.mode == "100755" else 0o644)


def _paths(raw: bytes) -> set[str]:
    return set(raw.decode("utf-8").rstrip("\0").split("\0")) - {""}


def _scope(root: Path, base: str, *, changes: str = "") -> set[str]:
    options = [f"--diff-filter={changes}"] if changes else []
    paths = _paths(
        _git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-renames",
            "--name-only",
            "-z",
            *options,
            base,
            "--",
            ".",
        )
    )
    if not changes or "A" in changes:
        paths.update(
            _paths(_git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "."))
        )
    return paths


def _base_tree(root: Path, base: str, scope: list[str]) -> dict[str, tuple[LocalFileMode, str]]:
    entries = {}
    for record in _git(root, "ls-tree", "-rz", base, "--", *scope).decode("utf-8").split("\0"):
        if not record:
            continue
        entry, path = record.split("\t", 1)
        mode, _, oid = entry.split()
        if path in scope:
            require(mode in {"100644", "100755", "120000"}, f"Unsupported Git file type: {path}")
            entries[path] = (cast(LocalFileMode, mode), oid)
    return entries


def git_blob(root: Path, revision: str, path: str) -> Blob:
    entry = _base_tree(root, revision, [path]).get(path)
    require(entry is not None, f"Missing pinned Git side: {path}")
    assert entry is not None
    return Blob(entry[0], _git(root, "cat-file", "blob", entry[1]))


def saved_blob(root: Path, start: ImprovementStart, path: str) -> Blob:
    """An absent approved file must stay absent even when Git has a version."""
    expected = start["files"][path]
    require(expected is not None, f"File absent at self-improvement start: {path}")
    assert expected is not None
    require(expected["mode"] != "120000", "Self-improvement requires regular files")
    source = storage_file(
        root, f".factory/memory/self-improvement/{start['parent']}/blobs/{expected['sha256']}"
    )
    require(source.is_file(), f"Missing self-improvement input: {path}")
    blob = Blob(expected["mode"], file_reader.read_bytes(source))
    require(blob.identity() == expected, f"Self-improvement input changed: {path}")
    return blob


def matches_git_start(root: Path, base: str, start: ImprovementStart) -> bool:
    files = start["files"]
    entries = _base_tree(root, base, list(files))
    return all(
        (_base_identity(root, entries[name]) if name in entries else None) == identity
        for name, identity in files.items()
    )


def git_link_identities(root: Path, revision: str, paths: list[str]) -> dict[str, LocalFile]:
    if not paths:
        return {}
    return {
        path: _base_identity(root, entry)
        for path, entry in _base_tree(root, revision, paths).items()
        if entry[0] == "120000"
    }


def current_blob(root: Path, name: str) -> Blob | None:
    path = root / name
    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
        return None
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError, NotADirectoryError:
        return None
    if stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return Blob("120000", os.fsencode(os.readlink(path)))
    require(stat.S_ISREG(mode), f"Unsupported working-tree file type: {name}")
    return Blob("100755" if mode & stat.S_IXUSR else "100644", file_reader.read_bytes(path))


def _canonical_diff(data: bytes) -> bytes:
    output = []
    headers = False
    for line in data.split(b"\n"):
        if line.startswith(b"diff --git "):
            match = _HEADER.fullmatch(line)
            if match is None:
                raise ValueError("Unexpected Git header in local diff")
            quote, path = match.group("quote", "path")
            line = (
                b"diff --git " + quote + b"a/" + path + quote + b" " + quote + b"b/" + path + quote
            )
            headers = True
        elif headers and line.startswith(b"Binary files "):
            # The canonical header already identifies the path, without temporary prefixes.
            line = BINARY_NOTICE.encode()
            headers = False
        elif line.startswith((b"@@", b"GIT binary patch")):
            headers = False
        elif headers and line.startswith((b"--- ", b"+++ ")):
            line = re.sub(rb'^((?:---|\+\+\+) "?[ab]/)(?:old|new)/', rb"\1", line)
        output.append(line)
    return b"\n".join(output)


def _patch(folder: Path, *, binary_patch: bool = True) -> bytes:
    command = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "--no-pager",
            "-c",
            "core.quotePath=true",
            "diff",
            "--no-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            *(["--binary"] if binary_patch else []),
            "--full-index",
            "--no-renames",
            "--no-relative",
            "--diff-algorithm=myers",
            "--no-indent-heuristic",
            "--unified=3",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "old",
            "new",
        ],
        cwd=folder,
        env=checkout_environment(),
        capture_output=True,
        check=False,
    )
    if command.returncode not in {0, 1} or command.stderr:
        raise ValueError("Unable to render the local Git diff")
    return _canonical_diff(command.stdout)


def capture(
    root: Path, *, base: str | None, scope: list[str] | None, binary_patch: bool = True
) -> LocalSnapshot:
    root = root.resolve()
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    base = (
        _git(root, "rev-parse", "--verify", "--end-of-options", f"{base or head}^{{commit}}")
        .decode()
        .strip()
    )
    paths = sorted(set(scope) if scope is not None else _scope(root, base))
    require(bool(paths), "Local review needs a changed file")
    require(all(valid_scope_path(path) and path != "." for path in paths), "Invalid local scope")
    entries = _base_tree(root, base, paths)
    files: dict[str, LocalFileSides] = {}
    observed: dict[str, LocalFile | None] = {}
    with tempfile.TemporaryDirectory(prefix="factory-local-review-") as temporary:
        folder = Path(temporary)
        (folder / "old").mkdir()
        (folder / "new").mkdir()
        for path in paths:
            entry = entries.get(path)
            old = Blob(entry[0], _git(root, "cat-file", "blob", entry[1])) if entry else None
            new = current_blob(root, path)
            observed[path] = new.identity() if new else None
            if old == new:
                continue
            if old is not None:
                old.write(folder / "old" / path)
            if new is not None:
                new.write(folder / "new" / path)
            files[path] = {
                "old": old.identity() if old else None,
                "new": observed[path],
            }
        require(bool(files), "Local review found no change in the requested scope")
        diff = _patch(folder, binary_patch=binary_patch)
    require(
        _git(root, "rev-parse", "--verify", "HEAD").decode().strip() == head,
        "Git HEAD changed during local capture",
    )
    payload: LocalSnapshotBasis = {
        "workspace": str(root),
        "base_sha": base,
        "head_sha": head,
        "files": files,
        "diff_sha256": sha256(diff).hexdigest(),
    }
    result = cast(LocalSnapshot, dict(payload))
    result.update(
        {
            "id": graph_identity(payload),
            "diff_base64": base64.b64encode(diff).decode("ascii"),
            "observed": observed,
            "entire_checkout": scope is None,
        }
    )
    return result


def accepted_base(root: Path, base: str | None) -> tuple[str, str]:
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    revision = (
        _git(root, "rev-parse", "--verify", "--end-of-options", f"{base or head}^{{commit}}")
        .decode()
        .strip()
    )
    return head, revision


def working_identity(root: Path, name: str) -> LocalFile | None:
    path = root / name
    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
        return None
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError, NotADirectoryError:
        return None
    if stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return Blob("120000", os.fsencode(os.readlink(path))).identity()
    require(stat.S_ISREG(mode), f"Unsupported working-tree file type: {name}")
    with path.open("rb") as source:
        return {
            "mode": "100755" if mode & stat.S_IXUSR else "100644",
            "sha256": hashlib.file_digest(source, "sha256").hexdigest(),
        }


def improvement_identity(root: Path, name: str) -> LocalFile | None:
    require(not relative(root, name).is_dir(), f"Expected an approved file: {name}")
    return working_identity(root, name)


def _base_identity(root: Path, entry: tuple[LocalFileMode, str]) -> LocalFile:
    mode, oid = entry
    env = checkout_environment()
    with subprocess.Popen(
        ["git", "cat-file", "blob", oid], cwd=root, env=env, stdout=subprocess.PIPE
    ) as process:
        source = process.stdout
        assert source is not None
        checksum = sha256()
        for chunk in iter(lambda: source.read(128 * 1024), b""):
            checksum.update(chunk)
        digest = checksum.hexdigest()
        require(process.wait() == 0, "Unable to fingerprint an old Git object")
    return {"mode": mode, "sha256": digest}


def git_renames(root: Path, base: str, head: str | None = None) -> dict[str, str]:
    records = iter(
        _git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--find-renames",
            "--name-status",
            "-z",
            base,
            *([head] if head else []),
            "--",
            ".",
        )
        .decode("utf-8")
        .rstrip("\0")
        .split("\0")
    )
    result = {}
    for status in records:
        if not status:
            continue
        path = next(records)
        if status.startswith("R"):
            result[path] = next(records)
    return result


def _classify_changes(
    policy: PathPolicy,
    files: dict[str, LocalFileSides],
    renames: dict[str, str],
) -> list[SelectedOperation]:
    pairs = {
        before: after
        for before, after in renames.items()
        if before in files
        and after in files
        and files[before]["new"] is None
        and files[after]["old"] is None
    }
    added: dict[tuple[str, str], list[str]] = defaultdict(list)
    deleted: dict[tuple[str, str], list[str]] = defaultdict(list)
    destinations = set(pairs.values())
    for path, sides in files.items():
        old, new = sides["old"], sides["new"]
        if old is None and new is not None and path not in destinations:
            added[new["mode"], new["sha256"]].append(path)
        if new is None and old is not None and path not in pairs:
            deleted[old["mode"], old["sha256"]].append(path)
    for identity, names in deleted.items():
        candidates = added.get(identity, [])
        if len(names) == len(candidates) == 1:
            pairs[names[0]] = candidates[0]
    destinations = set(pairs.values())
    rows = []
    for path, sides in files.items():
        if path in destinations:
            continue
        if path in pairs:
            row = selection.operation(policy, "rename", path, pairs[path])
        elif sides["old"] is None:
            row = selection.operation(policy, "add", None, path)
        elif sides["new"] is None:
            row = selection.operation(policy, "delete", path, None)
        else:
            row = selection.operation(policy, "modify", path, path)
        rows.append(row)
    return rows


def _uncertain(
    root: Path,
    base: str,
    policy: PathPolicy,
    rows: list[SelectedOperation],
    start: ImprovementStart | None,
) -> set[str]:
    if not start:
        return selection.uncertain_operations(rows)
    # Only approved paths share an origin. Outside names can signal a secret
    # move, but an unrelated copy (including the journal) is not a rename.
    kinds = {row["kind"] for row in rows}

    def outside(change: str) -> frozenset[bool]:
        paths = _scope(root, base, changes=change) - start["files"].keys()
        return frozenset(policy.classify(p).secret for p in paths)

    return selection.uncertain_operations(
        rows,
        outside_deletions=outside("D") if "add" in kinds else frozenset(),
        outside_additions=outside("A") if "delete" in kinds else frozenset(),
    )


def check_visibility(root: Path, snapshot: LocalSnapshot, policy: PathPolicy) -> None:
    rows = snapshot["selection"]
    uncertain = _uncertain(root, snapshot["base_sha"], policy, rows, snapshot["improvement_start"])
    require(
        uncertain == {row["id"] for row in rows if row["reason"] == selection.AMBIGUOUS_MOVE},
        "Self-improvement Review visibility changed; capture a new snapshot",
    )


def capture_filtered(
    root: Path,
    *,
    head: str,
    base: str,
    scope: list[str] | None,
    policy: PathPolicy,
    improvement_start: ImprovementStart | None = None,
    binary_patch: bool = True,
) -> LocalSnapshot:
    asked = set(scope) if scope is not None else None
    saved = improvement_start["files"] if improvement_start else {}
    if improvement_start:
        require(
            head == base and asked == saved.keys(),
            "Self-improvement requires its pinned Git revision and exact approved scope",
        )
    paths = sorted(saved if improvement_start else _scope(root, base) | (asked or set()))
    require(paths, "Local review needs a changed file")
    require(all(valid_scope_path(path) and path != "." for path in paths), "Invalid local scope")
    entries = {} if improvement_start else _base_tree(root, base, paths)
    files: dict[str, LocalFileSides] = {}
    observed = {}
    for path in paths:
        if improvement_start:
            old = saved[path]
            new = improvement_identity(root, path)
        else:
            old = _base_identity(root, entries[path]) if path in entries else None
            new = working_identity(root, path)
        observed[path] = new
        if old != new:
            files[path] = {"old": old, "new": new}
    renames = {} if improvement_start else git_renames(root, base)
    rows = _classify_changes(policy, files, renames)
    uncertain = _uncertain(root, base, policy, rows, improvement_start)
    if asked is not None:
        rows = [row for row in rows if {row["old"], row["new"]} & asked]
    error = selection.hold_uncertain(rows, uncertain)
    names = set(selection.paths(rows))
    visible = selection.visible_paths(rows)
    require(rows, "Local review found no change in the requested scope")
    with tempfile.TemporaryDirectory(prefix="factory-local-review-") as temporary:
        folder = Path(temporary)
        (folder / "old").mkdir()
        (folder / "new").mkdir()
        for path in visible:
            if improvement_start and files[path]["old"] is not None:
                saved_blob(root, improvement_start, path).write(folder / "old" / path)
            elif entry := entries.get(path):
                old_blob = Blob(entry[0], _git(root, "cat-file", "blob", entry[1]))
                require(
                    old_blob.identity() == files[path]["old"], "Base file changed during capture"
                )
                old_blob.write(folder / "old" / path)
            if new_blob := current_blob(root, path):
                require(new_blob.identity() == files[path]["new"], "File changed during capture")
                new_blob.write(folder / "new" / path)
        diff = _patch(folder, binary_patch=binary_patch) if visible else b""
    selection.record_counts(rows, parse_diff(diff.decode("utf-8", errors="replace")))
    # Exact renames are a file operation even when the staging patch uses separate paths.
    for row in rows:
        if row["kind"] == "rename" and row["role"] != "excluded":
            before, after = row["old"], row["new"]
            assert before is not None and after is not None
            if files[before]["old"] == files[after]["new"]:
                row["additions"] = row["deletions"] = 0
    payload: LocalSnapshotBasis = {
        "workspace": str(root.resolve()),
        "base_sha": base,
        "head_sha": head,
        "files": {path: files[path] for path in sorted(names)},
        "diff_sha256": sha256(diff).hexdigest(),
    }
    if improvement_start is not None:
        payload["improvement_start"] = improvement_start
    identity: dict[str, object] = {
        key: value for key, value in payload.items() if key != "diff_sha256"
    }
    if improvement_start:
        identity["selection"] = rows
    result = cast(LocalSnapshot, dict(payload))
    result.update(
        {
            "id": graph_identity(identity),
            "diff_base64": base64.b64encode(diff).decode("ascii"),
            "observed": {
                path: value
                for path, value in observed.items()
                if asked is None or path in names | asked
            },
            "entire_checkout": scope is None,
            "selection": rows,
        }
    )
    if error:
        result["selection_error"] = error
    require(matches_checkout(result, root), "Candidate changed during local capture")
    return result


def matches_checkout(
    snapshot: LocalSnapshot, root: Path, *, managed_commit: ManagedWorktreeCommit | None = None
) -> bool:
    root = root.resolve()
    if str(root) != snapshot["workspace"]:
        return False
    head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    observed = snapshot["observed"]
    if managed_commit is None:
        if head != snapshot["head_sha"]:
            return False
    else:
        if (
            head != managed_commit.sha
            or snapshot["base_sha"] != managed_commit.base_sha
            or snapshot["head_sha"] != managed_commit.base_sha
        ):
            return False
        entries = _base_tree(root, head, list(observed))
        for name, expected in observed.items():
            if name in managed_commit.supplemental:
                if name in entries:
                    return False
                continue
            entry = entries.get(name)
            if (_base_identity(root, entry) if entry is not None else None) != expected:
                return False
    if snapshot["entire_checkout"] and _scope(root, snapshot["base_sha"]) - observed.keys():
        return False
    identity = improvement_identity if "improvement_start" in snapshot else working_identity
    for name, expected in observed.items():
        if identity(root, name) != expected:
            return False
    return True
