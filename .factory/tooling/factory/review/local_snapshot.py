"""Read-only Git capture of the base and actual working-tree bytes of a local change."""

import base64
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import cast

from factory import file_reader
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.shapes import (
    LocalFile,
    LocalFileMode,
    LocalFileSides,
    LocalSnapshot,
    LocalSnapshotBasis,
)
from factory.runtime.workflow_core import graph_identity, require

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


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-optional-locks", "--literal-pathspecs", *args], cwd=root
    )


def _paths(raw: bytes) -> set[str]:
    return set(raw.decode("utf-8").rstrip("\0").split("\0")) - {""}


def _scope(root: Path, base: str) -> set[str]:
    return _paths(
        _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "--", ".")
    ) | _paths(_git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "."))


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


def _current(root: Path, name: str) -> Blob | None:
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
        elif line.startswith((b"@@", b"GIT binary patch")):
            headers = False
        elif headers and line.startswith((b"--- ", b"+++ ")):
            line = re.sub(rb'^((?:---|\+\+\+) "?[ab]/)(?:old|new)/', rb"\1", line)
        output.append(line)
    return b"\n".join(output)


def _patch(folder: Path) -> bytes:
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
            "--binary",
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
        capture_output=True,
        check=False,
    )
    if command.returncode not in {0, 1} or command.stderr:
        raise ValueError("Unable to render the local Git diff")
    return _canonical_diff(command.stdout)


def capture(root: Path, *, base: str | None, scope: list[str] | None) -> LocalSnapshot:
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
            new = _current(root, path)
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
        diff = _patch(folder)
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
    return {
        **payload,
        "id": graph_identity(payload),
        "diff_base64": base64.b64encode(diff).decode("ascii"),
        "observed": observed,
        "entire_checkout": scope is None,
    }


def matches_checkout(snapshot: LocalSnapshot, root: Path) -> bool:
    root = root.resolve()
    if (
        str(root) != snapshot["workspace"]
        or _git(root, "rev-parse", "--verify", "HEAD").decode().strip() != snapshot["head_sha"]
    ):
        return False
    observed = snapshot["observed"]
    if snapshot["entire_checkout"] and _scope(root, snapshot["base_sha"]) - observed.keys():
        return False
    for name, expected in observed.items():
        current = _current(root, name)
        if (current.identity() if current else None) != expected:
            return False
    return True
