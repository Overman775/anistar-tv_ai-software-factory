"""Preview and pin a local Worktree input without writing the owner's index."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from factory.git_environment import checkout_environment
from factory.isolated_runs.git_archive import _secret_path
from factory.isolated_runs.probe_deadline import time_left
from factory.runtime.workflow_core import Invalid, require

_MODES = {b"100644", b"100755"}
_INACTIVE = (
    "BISECT_START",
    "CHERRY_PICK_HEAD",
    "MERGE_HEAD",
    "REVERT_HEAD",
    "index.lock",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
)
_PRIVATE = ("refs", "factory", "input", "worktree")
_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "OverFactory",
    "GIT_AUTHOR_EMAIL": "worktree@overfactory.invalid",
    "GIT_COMMITTER_NAME": "OverFactory",
    "GIT_COMMITTER_EMAIL": "worktree@overfactory.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


@dataclass(frozen=True)
class CheckoutIdentity:
    root: str
    directory: tuple[int, int]
    git_directory: tuple[int, int]
    git_executable: str
    git_file: tuple[int, int, int, int]


@dataclass(frozen=True)
class InputFile:
    path: str
    sha256: str
    executable: bool


@dataclass(frozen=True)
class WorktreePreview:
    checkout: CheckoutIdentity
    head: str
    branch: str | None
    index_sha256: str
    tracked: tuple[InputFile, ...]
    deleted: tuple[str, ...]
    supplemental: tuple[InputFile, ...]
    excluded: tuple[str, ...]
    blocked: tuple[tuple[str, str], ...]

    @property
    def sha256(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class WorktreeInput:
    preview: WorktreePreview
    ref: str
    commit: str
    tree: str


def _key(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _version(info: os.stat_result) -> tuple[int, int, int, int]:
    return (*_key(info), info.st_mtime_ns, info.st_ctime_ns)


def _owned(path: Path, directory: bool) -> os.stat_result:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and (directory or info.st_nlink == 1),
        f"Unsafe checkout metadata: {path.name}",
    )
    return info


def _identity(root: Path) -> CheckoutIdentity:
    require(os.name == "posix", "Private Worktree input requires a POSIX checkout")
    require(root.is_absolute() and root.resolve() == root, "Use the physical Git root")
    executable = shutil.which("git", path=checkout_environment().get("PATH", os.defpath))
    require(executable is not None, "Git executable unavailable")
    assert executable is not None
    git = Path(executable).resolve(strict=True)
    require(
        Path(executable).is_absolute() and not git.is_relative_to(root), "Untrusted Git executable"
    )
    try:
        directory = _owned(root, True)
        metadata = _owned(root / ".git", True)
        _owned(root / ".git/objects", True)
        _owned(root / ".git/HEAD", False)
    except OSError:
        raise Invalid("Private Worktree input requires an owned primary checkout") from None
    require(
        not any(
            os.path.lexists(root / ".git" / name)
            for name in ("commondir", "info/grafts", "objects/info/alternates", "reftable")
        ),
        "Private Worktree input requires a primary Git directory without alternate storage",
    )
    return CheckoutIdentity(
        str(root), _key(directory), _key(metadata), str(git), _version(git.stat())
    )


def _git(
    checkout: CheckoutIdentity,
    *args: str,
    data: bytes | None = None,
    env: dict[str, str] | None = None,
    optional: bool = False,
) -> bytes:
    root = Path(checkout.root)
    try:
        result = subprocess.run(
            [
                checkout.git_executable,
                "--no-optional-locks",
                "--no-replace-objects",
                "--literal-pathspecs",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.logAllRefUpdates=false",
                "-c",
                "core.splitIndex=false",
                *args,
            ],
            cwd=root,
            env={**checkout_environment(), **(env or {}), "GIT_NO_LAZY_FETCH": "1"},
            input=data if data is not None else b"",
            capture_output=True,
            check=False,
            timeout=time_left(60),
        )
    except OSError, subprocess.TimeoutExpired:
        raise Invalid(f"Cannot run Git {args[0]} for Worktree input") from None
    if (
        result.returncode == 129
        and args[0] == "check-attr"
        and any(arg.startswith("--source=") for arg in args)
    ):
        raise Invalid("Worktree snapshots require Git with check-attr --source support")
    require(
        (result.returncode == 0 and not result.stderr)
        or (optional and result.returncode == 1 and not (result.stdout or result.stderr)),
        f"Git {args[0]} could not verify Worktree input",
    )
    return result.stdout


def _names(data: bytes) -> set[str]:
    return {os.fsdecode(path) for path in data.split(b"\0") if path}


def _path_bytes(paths: set[str]) -> bytes:
    return b"".join(os.fsencode(name) + b"\0" for name in sorted(paths))


def _oid(data: bytes) -> str:
    require(
        re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n", data) is not None,
        "Invalid Worktree Git object identity",
    )
    return data.rstrip(b"\n").decode("ascii")


def _parts(name: str) -> tuple[str, ...]:
    path = PurePosixPath(name)
    require(
        bool(path.parts)
        and not path.is_absolute()
        and path.as_posix() == name
        and not {"..", ".git"}.intersection(part.casefold() for part in path.parts)
        and "\0" not in name,
        "Invalid relative Worktree input path",
    )
    return path.parts


def _protected(name: str) -> bool:
    parts = _parts(name)
    return _secret_path(name) or (
        len(parts) >= 2
        and parts[0].casefold() == ".factory"
        and parts[1].casefold() in {"memory", "diagnostics", ".venv"}
    )


@contextmanager
def _directory(parent: Path | str, fd: int | None = None) -> Iterator[int]:
    child = os.open(parent, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


class _Files:
    """Read literal, singly linked regular files through no-follow directories."""

    def __init__(self, root_fd: int):
        self.root_fd = root_fd
        self.entries: dict[tuple[int, int, int, int], set[str]] = {}

    def read(self, name: str) -> tuple[bytes, os.stat_result]:
        try:
            return self._read(self.root_fd, _parts(name))
        except FileNotFoundError:
            raise
        except OSError, Invalid:
            raise Invalid("Unsafe or aliased Worktree input") from None

    def _read(self, parent: int, parts: tuple[str, ...]) -> tuple[bytes, os.stat_result]:
        name = parts[0]
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        version = _version(os.fstat(parent))
        entries = self.entries.get(version)
        if entries is None:
            entries = set(os.listdir(parent))
            self.entries[version] = entries
        require(name in entries, "Worktree input has an aliased spelling")
        if len(parts) > 1:
            with _directory(name, parent) as child:
                return self._read(child, parts[1:])
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe Worktree input")
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            require(
                _version(before) == _version(info)
                and stat.S_ISREG(before.st_mode)
                and before.st_nlink == 1,
                "Worktree input changed while opening",
            )
            content = stream.read()
            after = os.fstat(stream.fileno())
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            require(
                _version(after) == _version(before) == _version(current),
                "Worktree input changed while reading",
            )
        return content, info


def _index(root: Path) -> bytes:
    try:
        with _directory(root / ".git") as fd:
            content, info = _Files(fd).read("index")
    except OSError:
        raise Invalid("Cannot read the owner's Git index") from None
    require(
        info.st_uid == os.geteuid() and not info.st_mode & 0o022,
        "Cannot trust the owner's Git index",
    )
    return content


def _source(checkout: CheckoutIdentity) -> tuple[str, str | None, bytes]:
    root = Path(checkout.root)
    require(
        not any(os.path.lexists(root / ".git" / name) for name in _INACTIVE),
        "Finish the active Git operation before capturing Worktree input",
    )
    require(
        not _git(checkout, "rev-parse", "--shared-index-path").strip(),
        "Split Git index is unsupported",
    )
    top = _git(checkout, "rev-parse", "--show-toplevel")
    require(os.fsdecode(top.removesuffix(b"\n")) == checkout.root, "Use the primary Git root")
    head = _oid(_git(checkout, "rev-parse", "--verify", "HEAD^{commit}"))
    branch = _git(checkout, "symbolic-ref", "--quiet", "HEAD", optional=True)
    return head, os.fsdecode(branch.removesuffix(b"\n")) if branch else None, _index(root)


def _index_entries(
    checkout: CheckoutIdentity, env: dict[str, str] | None = None
) -> Iterator[tuple[bytes, bytes, bytes, bytes, str]]:
    args = ("ls-files", "--stage", "-v", "--sparse", "-z")
    for entry in _git(checkout, *args, env=env).split(b"\0")[:-1]:
        details, _, raw = entry.partition(b"\t")
        flag, mode, blob, stage = details.split()
        name = os.fsdecode(raw.rstrip(b"/") if mode == b"040000" else raw)
        yield flag, mode, blob, stage, name


def _git_inventory(
    checkout: CheckoutIdentity, head: str
) -> tuple[set[str], set[str], dict[str, str]]:
    tracked: set[str] = set()
    original: set[str] = set()
    blocked: dict[str, str] = {}
    for entry in _git(checkout, "ls-tree", "-rz", head).split(b"\0")[:-1]:
        details, _, raw = entry.partition(b"\t")
        name = os.fsdecode(raw)
        original.add(name)
        if details.split()[0] not in _MODES:
            blocked[name] = "Unsupported HEAD entry (link, submodule or special mode)"
    for flag, mode, _, stage, name in _index_entries(checkout):
        tracked.add(name)
        if flag != b"H" or mode not in _MODES or stage != b"0":
            blocked[name] = "Unsupported index entry (conflict, sparse checkout, link or submodule)"
    diff_args = ("diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff")
    visible = _names(_git(checkout, *diff_args, "--ita-visible-in-index", head))
    hidden = _names(_git(checkout, *diff_args, "--ita-invisible-in-index", head))
    blocked.update(dict.fromkeys(visible - hidden, "Intent-to-add entry must be staged explicitly"))
    return tracked, original, blocked


def _aliases(paths: set[str], blocked: dict[str, str]) -> None:
    entries: dict[str, str] = {}
    for path in sorted(paths):
        prefix = ""
        for part in _parts(path):
            prefix = f"{prefix}/{part}" if prefix else part
            key = unicodedata.normalize("NFC", prefix.casefold())
            known = entries.setdefault(key, prefix)
            if known != prefix:
                blocked[path] = "Case or Unicode alias in Git input"
                break


def _filters(
    checkout: CheckoutIdentity,
    names: set[str],
    blocked: dict[str, str],
    *,
    source: str | None = None,
) -> None:
    automatic = _git(checkout, "config", "--get", "core.autocrlf", optional=True).strip().lower()
    if automatic not in {b"", b"false", b"no", b"off", b"0"}:
        blocked[".gitattributes"] = "Git automatic checkout conversion is unsupported"
    if not names:
        return
    sources = (("--source=" + source,),) if source is not None else ((), ("--cached",))
    for opts in sources:
        response = _git(
            checkout,
            "check-attr",
            *opts,
            "-z",
            "--stdin",
            "filter",
            "text",
            "eol",
            "crlf",
            "ident",
            "working-tree-encoding",
            data=_path_bytes(names),
        ).split(b"\0")[:-1]
        for name, _, value in zip(response[::3], response[1::3], response[2::3], strict=True):
            if value not in {b"unspecified", b"unset"}:
                blocked[os.fsdecode(name)] = "Git checkout filter or conversion is unsupported"


def _file(name: str, content: bytes, info: os.stat_result) -> InputFile:
    return InputFile(name, hashlib.sha256(content).hexdigest(), bool(info.st_mode & stat.S_IXUSR))


def preview(root: Path, supplemental: tuple[str, ...] = ()) -> WorktreePreview:
    """Read-only preview. Only literal, explicitly selected untracked inputs get hashed."""
    checkout = _identity(root)
    head, branch, index = _source(checkout)
    tracked, original, blocked = _git_inventory(checkout, head)
    requested = set(supplemental)
    require(len(requested) == len(supplemental), "Duplicate supplemental Worktree input")
    for name in requested:
        _parts(name)
    untracked = _names(_git(checkout, "ls-files", "--others", "-z"))
    visible = _names(_git(checkout, "ls-files", "--others", "--exclude-standard", "-z"))
    ignored_staged = _names(
        _git(checkout, "ls-files", "--cached", "--ignored", "--exclude-standard", "-z")
    )
    blocked.update(dict.fromkeys(ignored_staged - original, "New staged input is ignored"))
    blocked.update(
        dict.fromkeys(requested - visible, "Supplemental input must be untracked and unignored")
    )
    included = tracked | requested
    _aliases(included | original, blocked)
    for name in included | original:
        if _protected(name):
            blocked[name] = "Protected path in Worktree input"
    _filters(checkout, included - blocked.keys(), blocked)

    tracked_files: list[InputFile] = []
    extra_files: list[InputFile] = []
    deleted = original - tracked
    with _directory(root) as fd:
        files = _Files(fd)
        for name in sorted(included - blocked.keys()):
            try:
                content, info = files.read(name)
            except FileNotFoundError:
                if name in requested:
                    blocked[name] = "Missing supplemental Worktree input"
                else:
                    deleted.add(name)
            except Invalid as exc:
                blocked[name] = str(exc)
            else:
                (extra_files if name in requested else tracked_files).append(
                    _file(name, content, info)
                )
    require(
        _identity(root) == checkout and _source(checkout) == (head, branch, index),
        "Source changed during Worktree preview",
    )
    return WorktreePreview(
        checkout,
        head,
        branch,
        hashlib.sha256(index).hexdigest(),
        tuple(tracked_files),
        tuple(sorted(deleted - blocked.keys())),
        tuple(extra_files),
        tuple(sorted(untracked - requested)),
        tuple(sorted(blocked.items())),
    )


def read_supplemental(root: Path, entry: InputFile) -> bytes:
    """Read an eligible supplemental file against its frozen hash and mode."""
    _parts(entry.path)
    require(not _protected(entry.path), "Protected supplemental Worktree input")
    with _directory(root) as fd:
        content, info = _Files(fd).read(entry.path)
    require(_file(entry.path, content, info) == entry, "Supplemental Worktree input changed")
    return content


def _write_start(root: Path, approved: WorktreePreview, copy: Path) -> tuple[str, str]:
    checkout = approved.checkout
    index = _index(root)
    require(
        hashlib.sha256(index).hexdigest() == approved.index_sha256,
        "Git index changed after Worktree preview",
    )
    # Git may create loose objects in any fan-out directory while writing the tree.
    objects = root / ".git/objects"
    for path in objects.iterdir():
        if re.fullmatch(r"[0-9a-f]{2}", path.name):
            _owned(path, True)
    copy.write_bytes(index)
    env = {"GIT_INDEX_FILE": str(copy)}
    staged = {name: (mode, blob) for _, mode, blob, _, name in _index_entries(checkout, env)}
    algorithm = "sha1" if len(approved.head) == 40 else "sha256"
    zero = b"0" * len(approved.head)
    updates = [b"0 " + zero + b"\t" + os.fsencode(name) + b"\0" for name in approved.deleted]
    with _directory(root) as fd:
        files = _Files(fd)
        for entry in approved.tracked:
            try:
                content, info = files.read(entry.path)
            except FileNotFoundError:
                raise Invalid("Tracked Worktree input disappeared during capture") from None
            require(
                _file(entry.path, content, info) == entry,
                "Tracked Worktree input changed during capture",
            )
            mode = b"100755" if entry.executable else b"100644"
            previous_mode, previous_blob = staged[entry.path]
            blob = hashlib.new(algorithm, f"blob {len(content)}\0".encode("ascii"))
            blob.update(content)
            expected = blob.hexdigest().encode("ascii")
            if expected == previous_blob and mode == previous_mode:
                continue
            if expected != previous_blob:
                stored = _oid(
                    _git(checkout, "hash-object", "-w", "--no-filters", "--stdin", data=content)
                )
                require(stored.encode("ascii") == expected, "Git stored unexpected Worktree bytes")
            updates.append(mode + b" " + expected + b"\t" + os.fsencode(entry.path) + b"\0")
    _git(checkout, "update-index", "-z", "--index-info", data=b"".join(updates), env=env)
    tree = _oid(_git(checkout, "write-tree", env=env))
    commit = _oid(
        _git(
            checkout,
            "commit-tree",
            "--no-gpg-sign",
            tree,
            "-p",
            approved.head,
            "-m",
            "Private Worktree input",
            env={**env, **_COMMIT_ENV},
        )
    )
    return tree, commit


def _check_metadata_path(base: Path, parts: tuple[str, ...]) -> None:
    # Git may create the missing suffix. Validate the whole existing prefix,
    # including an existing leaf, without accepting aliases.
    path = base
    for index, name in enumerate(parts):
        path /= name
        if not os.path.lexists(path):
            return
        _owned(path, directory=index < len(parts) - 1)
        require(name in os.listdir(path.parent), f"Unsafe checkout metadata: {name}")


def _private_ref(root: Path, key: str) -> str:
    require(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", key) is not None, "Invalid Worktree pin key"
    )
    _owned(root / ".git", True)
    path = root / ".git"
    parts = (*_PRIVATE, key)
    _check_metadata_path(path, ("packed-refs",))
    _check_metadata_path(path, parts)
    # Git appends to an existing reflog even with logAllRefUpdates disabled.
    _check_metadata_path(path, ("logs", *parts))
    return "/".join(parts)


def _pin_value(checkout: CheckoutIdentity, ref: str) -> bytes:
    require(
        not _git(checkout, "symbolic-ref", "--quiet", ref, optional=True),
        "Worktree pin must be a direct internal ref",
    )
    return _git(checkout, "rev-parse", "--verify", "--quiet", ref, optional=True)


def verify_pin(root: Path, captured: WorktreeInput) -> None:
    """Verify a queued input against its recorded identity, independently of new owner edits."""
    checkout = _identity(root)
    key = captured.ref.rsplit("/", 1)[-1]
    require(
        checkout == captured.preview.checkout and captured.ref == _private_ref(root, key),
        "Worktree pin belongs to a different checkout",
    )
    require(
        _pin_value(checkout, captured.ref) == f"{captured.commit}\n".encode("ascii"),
        "Worktree pin is missing or changed",
    )
    identity = _git(checkout, "rev-list", "--parents", "-n", "1", captured.commit).split()
    require(
        identity == [captured.commit.encode("ascii"), captured.preview.head.encode("ascii")]
        and _oid(_git(checkout, "rev-parse", "--verify", f"{captured.commit}^{{tree}}"))
        == captured.tree,
        "Worktree pin has a different tree or original parent",
    )


def create_detached(root: Path, captured: WorktreeInput, path: Path) -> None:
    """Materialize only the pinned tree without invoking hooks or checkout filters."""
    verify_pin(root, captured)
    blocked: dict[str, str] = {}
    _filters(
        captured.preview.checkout,
        {entry.path for entry in captured.preview.tracked},
        blocked,
        source=captured.commit,
    )
    require(not blocked, "Git checkout conversion changed before private materialization")
    _git(
        captured.preview.checkout,
        "worktree",
        "add",
        "--quiet",
        "--detach",
        "--",
        str(path),
        captured.commit,
    )
    verify_pin(root, captured)


def verify_checkout(workspace: Path, captured: WorktreeInput) -> None:
    """Check the frozen tracked and supplemental bytes before assignment."""
    with _directory(workspace) as fd:
        files = _Files(fd)
        for entry in (*captured.preview.tracked, *captured.preview.supplemental):
            content, info = files.read(entry.path)
            require(_file(entry.path, content, info) == entry, "Private Worktree input changed")
        for name in captured.preview.deleted:
            require(not (workspace / name).exists(), "Deleted Worktree input reappeared")


def capture(root: Path, approved: WorktreePreview, *, key: str) -> WorktreeInput:
    """Write tracked bytes and atomically pin the exact approved input under a private ref."""
    require(not approved.blocked, "Resolve blocked Worktree input paths before capture")
    supplemental = tuple(entry.path for entry in approved.supplemental)
    require(preview(root, supplemental) == approved, "Source changed after Worktree preview")
    ref = _private_ref(root, key)
    with tempfile.TemporaryDirectory(prefix="factory-worktree-input-") as scratch:
        tree, commit = _write_start(root, approved, Path(scratch) / "index")
    require(preview(root, supplemental) == approved, "Source changed during Worktree capture")
    captured = WorktreeInput(approved, ref, commit, tree)
    if not _pin_value(approved.checkout, ref):
        _private_ref(root, key)
        _git(approved.checkout, "update-ref", "--no-deref", ref, commit, "0" * len(commit))
    verify_pin(root, captured)
    return captured
