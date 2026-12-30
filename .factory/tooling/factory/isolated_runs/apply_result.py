"""Preview and write an archived Worktree contribution without changing the index."""

import json
import os
import stat
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path

from factory.isolated_runs.contracts import ApplyImage, ApplyIntent
from factory.isolated_runs.worktree_input import (
    _MODES,
    CheckoutIdentity,
    InputFile,
    WorktreePreview,
    _aliases,
    _directory,
    _file,
    _Files,
    _filters,
    _git,
    _git_inventory,
    _identity,
    _parts,
    _protected,
    _source,
    preview,
)
from factory.runtime.workflow_core import Invalid, digest, require

_PREVIEW_LIMIT = 48_000


@dataclass(frozen=True)
class Source:
    checkout: CheckoutIdentity
    head: str
    branch: str | None
    index_sha256: str

    @property
    def sha256(self) -> str:
        return digest(json.dumps(asdict(self), sort_keys=True).encode("ascii"))


def source(root: Path) -> Source:
    checkout = _identity(root)
    head, branch, index = _source(checkout)
    return Source(checkout, head, branch, digest(index))


@dataclass(frozen=True)
class GitImage:
    object_id: str
    executable: bool


@dataclass(frozen=True)
class Delta:
    patch: bytes
    prior: dict[str, GitImage | None]
    accepted: dict[str, GitImage | None]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(sorted(self.prior))

    def preview(self) -> tuple[str, bool]:
        return (
            self.patch[:_PREVIEW_LIMIT].decode("utf-8", "backslashreplace"),
            len(self.patch) > _PREVIEW_LIMIT,
        )


def contribution(checkout: CheckoutIdentity, start: str, result: str) -> Delta:
    options = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-relative")
    args = (start, result, "--")
    records = _git(
        checkout, "diff", "--raw", "--no-abbrev", "-z", "--ignore-submodules=none", *options, *args
    ).split(b"\0")[:-1]
    prior: dict[str, GitImage | None] = {}
    accepted: dict[str, GitImage | None] = {}
    for raw, name in zip(records[::2], records[1::2], strict=True):
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError:
            raise Invalid("The contribution contains a path without a UTF-8 spelling") from None
        old, new, old_blob, new_blob, _ = raw.split()
        require(
            {old[1:], new} <= (_MODES | {b"000000"}) and not _protected(path),
            f"Unsupported result path or mode: {path}",
        )
        prior[path] = (
            None if old == b":000000" else GitImage(old_blob.decode("ascii"), old == b":100755")
        )
        accepted[path] = (
            None if new == b"000000" else GitImage(new_blob.decode("ascii"), new == b"100755")
        )
    # A directory/file replacement cannot be applied as independent file images.
    for path in prior:
        parts = _parts(path)
        require(
            not any("/".join(parts[:i]) in prior for i in range(1, len(parts))),
            f"Directory/file replacement requires manual integration: {path}",
        )
    patch = _git(
        checkout,
        "-c",
        "diff.context=3",
        "diff",
        "--binary",
        "--full-index",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        *options,
        *args,
    )
    return Delta(patch, prior, accepted)


@dataclass(frozen=True)
class File:
    content: bytes
    mode: int

    def identity(self) -> ApplyImage:
        return ApplyImage(sha256=digest(self.content), mode=self.mode)


type Images = dict[str, File | None]


def identities(files: Images) -> dict[str, ApplyImage | None]:
    return {path: value.identity() if value else None for path, value in files.items()}


def _check_spelling(parent: int, name: str, path: str) -> bool:
    names = os.listdir(parent)
    key = unicodedata.normalize("NFC", name.casefold())
    require(
        not any(
            item != name and unicodedata.normalize("NFC", item.casefold()) == key for item in names
        ),
        f"Case or Unicode alias at {path}",
    )
    return name in names


@contextmanager
def _parent(
    directory: int, parts: tuple[str, ...], path: str, *, create: bool = False
) -> Iterator[int | None]:
    part, *rest = parts
    present = _check_spelling(directory, part, path)
    if not rest or not present:
        require(
            os.access(".", os.W_OK | os.X_OK, dir_fd=directory),
            f"Result directory is not writable: {path}",
        )
    if not rest:
        yield directory
        return
    if not present:
        if not create:
            yield None
            return
        os.mkdir(part, dir_fd=directory)
        os.fsync(directory)
    with _directory(part, directory) as child:
        info = os.fstat(child)
        require(
            info.st_dev == os.fstat(directory).st_dev
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022,
            f"Unsafe result directory: {path}",
        )
        with _parent(child, tuple(rest), path, create=create) as parent:
            yield parent


def _read(directory: int, name: str, path: str) -> File | None:
    try:
        data, info = _Files(directory).read(name)
    except FileNotFoundError:
        return None
    except Invalid:
        raise Invalid(f"Unsafe result preimage: {path}") from None
    mode = stat.S_IMODE(info.st_mode)
    require(
        info.st_dev == os.fstat(directory).st_dev
        and info.st_uid == os.geteuid()
        and not mode & 0o7022,
        f"Unsupported working file permissions: {path}",
    )
    return File(data, mode)


def images(directory: int, paths: tuple[str, ...]) -> Images:
    current: Images = {}
    for path in paths:
        parts = _parts(path)
        try:
            with _parent(directory, parts, path) as parent:
                current[path] = None if parent is None else _read(parent, parts[-1], path)
        except OSError as exc:
            raise Invalid(f"Cannot read result preimage {path}: {exc.strerror}") from None
    return current


@dataclass(frozen=True)
class Prepared:
    before: Images
    after: Images


type Edit = tuple[int, int, list[bytes]]


def _edits(base: list[bytes], content: list[bytes]) -> list[Edit]:
    return [
        (start, end, content[first:last])
        for operation, start, end, first, last in SequenceMatcher(
            None, base, content, autojunk=False
        ).get_opcodes()
        if operation != "equal"
    ]


def _base_edits(base: list[bytes], content: list[bytes], path: str) -> list[Edit]:
    """Reject repeated text when scanning from opposite ends changes the attribution."""
    forward = _edits(base, content)
    reverse = [
        (len(base) - end, len(base) - start, list(reversed(replacement)))
        for start, end, replacement in reversed(_edits(base[::-1], content[::-1]))
    ]
    require(forward == reverse, f"Ambiguous edit against the original file: {path}")
    return forward


def _merge_content(base: bytes, owner: bytes, accepted: bytes, path: str) -> bytes:
    if owner == base:
        return accepted
    if accepted == base:
        return owner
    require(
        not any(b"\0" in content for content in (base, owner, accepted)),
        f"Contribution conflicts with a changed binary file: {path}",
    )
    lines = base.split(b"\n")
    # Compose replacements in the start blob's coordinates. No hunk ever
    # searches the owner's edited file for another location.
    owner_edits = _base_edits(lines, owner.split(b"\n"), path)
    result_edits = _base_edits(lines, accepted.split(b"\n"), path)
    pieces: list[bytes] = []
    cursor = 0
    previous: Edit | None = None
    for edit in sorted((*owner_edits, *result_edits), key=lambda item: (item[0], item[1])):
        start, end, replacement = edit
        require(
            start >= cursor
            and not (previous is not None and previous[0] == start and previous[1] == start)
            and not (previous is not None and start == end == cursor and previous[1] == cursor),
            f"Contribution conflicts with the owner checkout at {path}",
        )
        pieces.extend(lines[cursor:start])
        pieces.extend(replacement)
        cursor = end
        previous = edit
    return b"\n".join([*pieces, *lines[cursor:]])


def _integrate(
    checkout: CheckoutIdentity,
    path: str,
    original: GitImage | None,
    accepted: GitImage | None,
    owner: File | None,
) -> File | None:
    if original is None:
        require(owner is None, f"Contribution conflicts with an existing owner path: {path}")
        assert accepted is not None
        content = _git(checkout, "cat-file", "blob", accepted.object_id)
        return File(content, 0o755 if accepted.executable else 0o644)
    require(owner is not None, f"Contribution conflicts with an owner deletion: {path}")
    assert owner is not None
    base = _git(checkout, "cat-file", "blob", original.object_id)
    owner_executable = bool(owner.mode & stat.S_IXUSR)
    if accepted is None:
        require(
            owner.content == base and owner_executable == original.executable,
            f"Contribution conflicts with the owner checkout at {path}",
        )
        return None
    require(
        accepted.executable == original.executable or owner_executable == original.executable,
        f"Contribution conflicts with the owner file mode at {path}",
    )
    content = _git(checkout, "cat-file", "blob", accepted.object_id)
    mode = owner.mode
    if accepted.executable != original.executable:
        mode = mode | ((mode & 0o444) >> 2) if accepted.executable else mode & ~0o111
    return File(_merge_content(base, owner.content, content, path), mode)


def prepare(src: Source, delta: Delta, start: str, result: str, directory: int) -> Prepared:
    names = set(delta.paths)
    tracked, original, blocked = _git_inventory(src.checkout, src.head)
    _aliases(tracked | original | names, blocked)
    _filters(src.checkout, names, blocked)
    for snapshot in (start, result):
        _filters(src.checkout, names, blocked, source=snapshot)
    require(not blocked, "Cannot apply with unsupported Git entries: " + ", ".join(sorted(blocked)))
    before = images(directory, delta.paths)
    after = {
        path: _integrate(src.checkout, path, delta.prior[path], delta.accepted[path], before[path])
        for path in delta.paths
    }
    for path in after:
        require(before[path] != after[path], f"Contribution already present at {path}")
    return Prepared(before, after)


def write_images(directory: int, staging: Path, prepared: Prepared, expected: Source) -> None:
    """Stage replacements on the checkout disk, then write each authorized image."""
    with tempfile.TemporaryDirectory(prefix="factory-apply-", dir=staging) as temp:
        pending: dict[str, Path] = {}
        for number, (path, file) in enumerate(prepared.after.items()):
            if file is not None:
                pending[path] = Path(temp) / str(number)
                with pending[path].open("xb") as stream:
                    stream.write(file.content)
                    os.fchmod(stream.fileno(), file.mode)
                    stream.flush()
                    os.fsync(stream.fileno())
        require(
            source(Path(expected.checkout.root)) == expected
            and images(directory, tuple(prepared.before)) == prepared.before,
            "The owner checkout changed before writing",
        )
        for path in prepared.after:
            parts = _parts(path)
            try:
                with _parent(directory, parts, path, create=True) as parent:
                    assert parent is not None
                    name = parts[-1]
                    require(
                        _read(parent, name, path) == prepared.before[path],
                        f"Owner checkout changed before writing {path}",
                    )
                    if path in pending:
                        os.replace(pending[path], name, dst_dir_fd=parent)
                    else:
                        os.unlink(name, dir_fd=parent)
                    os.fsync(parent)
            except OSError as exc:
                raise Invalid(f"Cannot write result path {path}: {exc.strerror}") from None


def sync_parents(directory: int, paths: tuple[str, ...]) -> None:
    for path in paths:
        with _parent(directory, _parts(path), path) as parent:
            require(parent is not None, f"Result parent directory changed: {path}")
            assert parent is not None
            os.fsync(parent)


def combined(root: Path, intent: ApplyIntent) -> WorktreePreview:
    snapshot = preview(root)
    with _directory(root) as directory:
        require(
            identities(images(directory, tuple(intent.after))) == intent.after,
            "Applied working files changed after the recorded result",
        )
    tracked = {entry.path: entry for entry in snapshot.tracked}
    added = {}
    for path, value in intent.after.items():
        entry = (
            InputFile(path, value.sha256, bool(value.mode & stat.S_IXUSR))
            if value is not None
            else None
        )
        if path in tracked:
            require(tracked[path] == entry, f"Applied working file changed while captured: {path}")
        elif entry is not None:
            added[path] = entry
    # The same inventory is hashed and copied, including applied additions outside the index.
    return replace(
        snapshot,
        supplemental=tuple(added[path] for path in sorted(added)),
        excluded=tuple(path for path in snapshot.excluded if path not in added),
    )


def materialize(root: Path, snapshot: WorktreePreview, target: Path) -> dict[str, str]:
    require(
        not snapshot.blocked,
        "Combined checkout has unsupported inputs: "
        + ", ".join(path for path, _ in snapshot.blocked),
    )
    entries = (*snapshot.tracked, *snapshot.supplemental)
    with _directory(root) as directory:
        files = _Files(directory)
        for entry in entries:
            content, info = files.read(entry.path)
            require(_file(entry.path, content, info) == entry, "Combined check input changed")
            destination = target / entry.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
            destination.chmod(0o755 if entry.executable else 0o644)
    return {entry.path: entry.sha256 for entry in entries}
