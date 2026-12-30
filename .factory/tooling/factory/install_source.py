"""Prepare one verified, unpublished Local distribution from an owned source."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from factory import file_reader
from factory.runtime.workflow_core import Invalid, digest, require
from factory.source_digest import component_local_entry

if TYPE_CHECKING:
    from factory.locations import DirectoryIdentity
    from factory.runtime.contracts import InstalledSource

_LAB_SRC = PurePosixPath("factories/current/src")
_LAB_LESSONS = _LAB_SRC.parent / "lessons"
_POSIX_LAUNCHER = PurePosixPath(".factory/tooling/bin/cli")
_REQUIRED = frozenset(
    ".factory/" + name
    for name in (
        "factory.example.yaml",
        "graphs/implement.yaml",
        "project/project.yaml",
        "tooling/bootstrap.py",
        "tooling/bin/cli",
        "tooling/bin/cli.cmd",
        "tooling/factory/cli.py",
        "tooling/factory/runtime/workflow_core.py",
        "tooling/requirements.txt",
    )
)
_METHOD = frozenset(
    {
        ".env.example",
        ".gitignore",
        "adapters",
        "contracts",
        "factory.example.yaml",
        "gates",
        "graphs",
        "hosts.local.example.yaml",
        "integrations",
        "licenses",
        "project",
        "review-rules",
        "roles",
        "service",
        "skills",
        "tooling",
        "workflow",
    }
)
_PROJECT = frozenset(
    {
        "examples",
        "instructions",
        "project.yaml",
        "project.example.yaml",
        "review-filters.example.yaml",
        "review-rules.example.yaml",
    }
)
_EXCLUDED = frozenset(
    {
        ".git",
        ".venv",
        ".ocr",
        ".python",
        ".venv.setup.lock",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".DS_Store",
        "htmlcov",
        ".env",
        "auth.json",
        "credentials.json",
        "secrets",
    }
)
_FILE = 0o100644
_EXEC = 0o100755
_LINK = 0o120000
_TREE = 0o040000


@dataclass(frozen=True)
class SourceOrigin:
    kind: str
    location: str
    revision: str | None


@dataclass(frozen=True)
class OwnedFile:
    path: str
    mode: int
    sha256: str


@dataclass(frozen=True)
class PreparedSource:
    root: Path
    origin: SourceOrigin
    files: tuple[OwnedFile, ...]

    @property
    def sha256(self) -> str:
        """Identify the owned bytes and modes independently of their origin."""
        return digest(json.dumps([asdict(entry) for entry in self.files]).encode())

    def verify(self) -> None:
        expected = {entry.path: entry for entry in self.files}
        found = set()
        require(self.root.is_dir() and not self.root.is_symlink(), "Missing staged distribution")
        for directory, subdirs, filenames in self.root.walk(on_error=_raise_walk_error):
            for name in subdirs:
                require(not (directory / name).is_symlink(), "Unexpected staged directory link")
            for name in filenames:
                path = directory / name
                key = path.relative_to(self.root).as_posix()
                entry = expected.get(key)
                require(entry is not None, f"Unexpected staged distribution member: {key}")
                assert entry is not None
                mode = path.lstat().st_mode
                require(
                    stat.S_ISREG(mode)
                    and (os.name == "nt" or stat.S_IMODE(mode) == _staged_mode(entry.mode))
                    and digest(file_reader.read_bytes(path)) == entry.sha256,
                    f"Changed staged distribution member: {key}",
                )
                found.add(key)
        require(found == expected.keys(), "Missing staged distribution member")


def _staged_mode(mode: int) -> int:
    return 0o755 if mode == _EXEC else 0o644


def _raise_walk_error(error: OSError) -> None:
    raise error


def _owned(path: PurePosixPath) -> bool:
    parts = path.parts
    if any(
        name.casefold() in _EXCLUDED
        or name.casefold().startswith((".coverage", ".env.", "credentials.", "secrets."))
        and name != ".env.example"
        or Path(name).suffix.casefold()
        in {".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".pem", ".key"}
        for name in parts
    ):
        return False
    match parts:
        case (".factory",):
            return True
        case (".factory", "tooling", "tests", *_):
            return False
        case (".factory", "project", project_member, *_):
            return project_member in _PROJECT
        case (".factory", "integrations", _, runtime_entry, *_) if (
            component_local_entry(runtime_entry) or runtime_entry == "ca"
        ):
            return False
        case (".factory", category, *_):
            return category in _METHOD
        case (".agents" | ".claude",):
            return True
        case (".agents" | ".claude", "skills", *rest):
            return len(rest) <= 1
        case ("lessons",):
            return True
        case ("lessons", member):
            return member == ".gitkeep" or member.endswith(".md")
        case (name,):
            return name in {"LICENSE", "LICENSE.md", "NOTICE", "NOTICE.md"}
        case _:
            return False


def _layout(candidates: Iterable[PurePosixPath]) -> PurePosixPath:
    roots = list(candidates)
    require(len(roots) == 1, "Expected exactly one distribution layout (.factory or Lab checkout)")
    return roots[0]


def _source_path(path: PurePosixPath, layout: PurePosixPath) -> PurePosixPath | None:
    if layout == _LAB_SRC and path.is_relative_to(_LAB_LESSONS):
        return PurePosixPath("lessons") / path.relative_to(_LAB_LESSONS)
    if path.is_relative_to(layout):
        relative = path.relative_to(layout)
        if layout != _LAB_SRC or relative.parts[:1] != ("lessons",):
            return relative
    return None


def _validate_path(path: PurePosixPath, seen: dict[str, PurePosixPath]) -> None:
    require(
        all(
            name not in {".", ".."}
            and "\\" not in name
            and ":" not in name
            and name == name.rstrip(" .")
            and not any(ord(char) < 32 for char in name)
            for name in path.parts
        )
        and not path.is_absolute(),
        f"Unsafe distribution path: {path}",
    )
    for prefix in (path, *path.parents):
        key = unicodedata.normalize("NFC", prefix.as_posix()).casefold()
        require(seen.setdefault(key, prefix) == prefix, f"Colliding distribution path: {path}")


def _generated_integration_link(path: PurePosixPath, data: bytes, files: set[str]) -> bool:
    """Recognize generated visibility links without inspecting their installed target."""
    match path.parts:
        case (".agents" | ".claude", "skills", name):
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or name in {"acpx", "ocr"}:
                return False
        case _:
            return False
    component = PurePosixPath(".factory/integrations") / name
    if (component / "integration.yaml").as_posix() not in files:
        return False
    # The Git skill backend exposes the installed root. Graphify exposes its skill subdir.
    target = PurePosixPath("../..") / component / "installed"
    if name == "graphify":
        target /= "skill"
    return data in {os.fsencode(target), os.fsencode(Path(target))}


def _link_template(path: PurePosixPath, data: bytes, files: set[str]) -> None:
    parts = path.parts
    name = parts[-1]
    target = f".factory/skills/{name}/SKILL.md"
    require(
        len(parts) == 3
        and parts[0] in {".agents", ".claude"}
        and parts[1] == "skills"
        and data == os.fsencode(f"../../.factory/skills/{name}")
        and target in files,
        f"Unsafe distribution link template: {path}",
    )


def _materialize(
    root: Path, origin: SourceOrigin, contents: dict[PurePosixPath, tuple[int, bytes]]
) -> PreparedSource:
    files = {path.as_posix() for path, (mode, _) in contents.items() if mode != _LINK}
    missing = _REQUIRED - files
    require(not missing, f"Missing required distribution files: {', '.join(sorted(missing))}")
    if origin.kind == "git" or os.name != "nt":
        require(contents[_POSIX_LAUNCHER][0] == _EXEC, "POSIX launcher must be executable")
    seen: dict[str, PurePosixPath] = {}
    entries = []
    for path, (mode, data) in sorted(contents.items()):
        _validate_path(path, seen)
        if mode == _LINK and _generated_integration_link(path, data, files):
            continue
        if mode == _LINK or path.parts[0] in {".agents", ".claude"}:
            require(mode == _LINK, f"Expected a discovery link template: {path}")
            _link_template(path, data, files)
        target = root / path
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
        target.chmod(_staged_mode(mode))
        entries.append(OwnedFile(path.as_posix(), mode, digest(data)))
    prepared = PreparedSource(root, origin, tuple(entries))
    prepared.verify()
    return prepared


def _directory(path: Path) -> bool:
    require(
        not path.is_symlink() and not path.is_junction(),
        f"Unsafe distribution directory link: {path.name}",
    )
    return path.is_dir()


def _local_root(source: Path) -> tuple[Path, Path, bool]:
    physical = source
    require(physical.is_dir(), "Local source must be a directory")
    choices = [
        layout
        for layout in (PurePosixPath(), _LAB_SRC)
        if (physical / layout / ".factory").exists()
        or (physical / layout / ".factory").is_symlink()
    ]
    layout = _layout(choices)
    method = physical / layout
    lab = layout == _LAB_SRC or physical.parts[-3:] == _LAB_SRC.parts
    if lab:
        for directory in (method, method.parent, method.parent.parent):
            require(
                _directory(directory) and directory.resolve() == directory, "Unsafe Lab source path"
            )
    require(_directory(method / ".factory"), "Expected a .factory directory")
    lessons = method.parent / "lessons" if lab else method / "lessons"
    require(
        not (lab and ((method / "lessons").exists() or (method / "lessons").is_symlink())),
        "Colliding Lab lessons catalogs",
    )
    return method, lessons, lab


def _local_files(method: Path, lessons: Path, lab: bool) -> dict[PurePosixPath, tuple[int, bytes]]:
    contents: dict[PurePosixPath, tuple[int, bytes]] = {}

    def collect(file: Path, relative: PurePosixPath) -> None:
        if not _owned(relative):
            return
        mode = file.lstat().st_mode
        if stat.S_ISDIR(mode):
            require(not file.is_junction(), f"Unsafe distribution directory link: {relative}")
            for member in file.iterdir():
                collect(member, relative / member.name)
        elif stat.S_ISLNK(mode):
            contents[relative] = _LINK, os.fsencode(file.readlink())
        else:
            require(stat.S_ISREG(mode), f"Unsupported distribution member: {relative}")
            contents[relative] = (
                _EXEC if mode & stat.S_IXUSR else _FILE,
                file_reader.read_bytes(file),
            )

    for member in method.iterdir():
        if member.name != "lessons":
            collect(member, PurePosixPath(member.name))
    if _directory(lessons):
        collect(lessons, PurePosixPath("lessons"))
    else:
        require(
            lab and not lessons.exists(), "Standalone distribution must carry a lessons catalog"
        )
    return contents


def _git(home: Path, repository: Path, *args: str, stdin: bytes | None = None) -> bytes:
    search_path = os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))
    executable = shutil.which("git", path=search_path)
    require(executable is not None, "Git is required in an absolute PATH directory")
    assert executable is not None
    environment = {
        "PATH": search_path,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if os.name == "nt":
        environment.update(
            (key, os.environ[key]) for key in ("SystemRoot", "SystemDrive") if key in os.environ
        )
    try:
        return subprocess.run(
            [
                executable,
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.file.allow=always",
                "-c",
                "protocol.https.allow=always",
                "-c",
                "protocol.ssh.allow=always",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "credential.helper=",
                *args,
            ],
            cwd=repository,
            env=environment,
            input=stdin,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except OSError, subprocess.SubprocessError:
        raise Invalid(f"Git {args[0]} failed for the pinned distribution source") from None


def _git_files(
    repository: str, revision: str, home: Path
) -> dict[PurePosixPath, tuple[int, bytes]]:
    repo = home / "objects"
    repo.mkdir()
    _git(
        home,
        repo,
        "init",
        "--bare",
        "--template=",
        f"--object-format={'sha256' if len(revision) == 64 else 'sha1'}",
    )
    _git(
        home,
        repo,
        "fetch",
        "--no-tags",
        "--depth=1",
        "--no-recurse-submodules",
        "--",
        repository,
        revision,
    )
    require(
        _git(home, repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip()
        == revision.encode(),
        "Git source did not resolve to its pinned commit",
    )
    tree: dict[PurePosixPath, tuple[int, bytes]] = {}
    for record in _git(home, repo, "ls-tree", "-rzt", revision).split(b"\0"):
        if record:
            header, name = record.split(b"\t", 1)
            mode_text, _, oid = header.split()
            tree[PurePosixPath(os.fsdecode(name))] = int(mode_text, 8), oid
    layout = _layout(root for root in (PurePosixPath(), _LAB_SRC) if root / ".factory" in tree)
    require(tree[layout / ".factory"][0] == _TREE, "Expected a .factory directory")
    if layout != _LAB_SRC:
        require(
            tree.get(PurePosixPath("lessons"), (0, b""))[0] == _TREE,
            "Standalone distribution must carry a lessons catalog",
        )
    else:
        require(
            layout / "lessons" not in tree and tree.get(_LAB_LESSONS, (_TREE, b""))[0] == _TREE,
            "Unsafe or colliding Lab lessons catalog",
        )
    selected: dict[PurePosixPath, tuple[int, bytes]] = {}
    for path, (mode, oid) in tree.items():
        relative = _source_path(path, layout)
        if relative and _owned(relative) and mode != _TREE:
            require(mode in {_FILE, _EXEC, _LINK}, f"Unsupported distribution member: {relative}")
            selected[relative] = mode, oid
    objects = BytesIO(
        _git(
            home,
            repo,
            "cat-file",
            "--batch",
            stdin=b"".join(oid + b"\n" for _, oid in selected.values()),
        )
    )
    files: dict[PurePosixPath, tuple[int, bytes]] = {}
    for path, (mode, oid) in selected.items():
        found, kind, size = objects.readline().split()
        require(found == oid and kind == b"blob", f"Expected Git blob: {path}")
        files[path] = mode, objects.read(int(size))
        require(objects.read(1) == b"\n", f"Incomplete Git blob: {path}")
    return files


def _destination(destination: Path, owned: DirectoryIdentity | None, source: Path | None) -> None:
    require(
        destination.is_absolute() and destination.resolve() == destination,
        "Installation destination must be a canonical absolute path",
    )
    if source is not None:
        require(
            not source.is_relative_to(destination) and not destination.is_relative_to(source),
            "Distribution source overlaps installation destination",
        )
    if owned is not None:
        info = destination.stat()
        require(
            destination.is_dir()
            and owned.directory == destination
            and owned.physical_key == (info.st_dev, info.st_ino),
            "Installation destination identity changed",
        )
    elif destination.exists():
        require(
            destination.is_dir() and next(destination.iterdir(), None) is None,
            "Installation destination is not empty or owned",
        )


@contextmanager
def prepare_install_source(
    source: InstalledSource,
    *,
    destination: Path,
    scratch: Path,
    owned_destination: DirectoryIdentity | None = None,
) -> Iterator[PreparedSource]:
    """Return bytes in private staging. Existing destination ownership comes from maintenance."""
    if source["kind"] == "local":
        physical = Path(source["path"])
        require(physical.is_absolute(), "Local source must be an absolute path")
        physical = physical.resolve(strict=True)
        origin = SourceOrigin("local", str(physical), None)
    else:
        repository = source["repository"]
        revision = source["revision"]
        require(
            re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision), "Expected a pinned Git commit"
        )
        physical = Path(repository)
        if physical.is_absolute():
            physical = physical.resolve(strict=True)
            repository = str(physical)
        else:
            physical = None
            url = urlsplit(repository)
            require(
                url.scheme in {"https", "ssh"}
                and url.hostname
                and url.password is None
                and (url.username is None or url.scheme == "ssh")
                and not url.query
                and not url.fragment,
                "Expected a credential-free HTTPS or SSH Git source",
            )
        origin = SourceOrigin("git", repository, revision)

    _destination(destination, owned_destination, physical)
    require(
        scratch.is_absolute()
        and scratch.resolve(strict=True) == scratch
        and scratch.is_dir()
        and not scratch.is_relative_to(destination)
        and (physical is None or not scratch.is_relative_to(physical)),
        "Distribution staging requires a separate canonical scratch directory",
    )
    local = _local_root(physical) if source["kind"] == "local" and physical is not None else None
    if local is not None:
        _, lessons, _ = local
        _destination(destination, owned_destination, lessons)
        require(not scratch.is_relative_to(lessons), "Scratch overlaps the lessons catalog")
    with tempfile.TemporaryDirectory(dir=scratch, prefix="factory-source-") as temporary:
        work = Path(temporary)
        if local is not None:
            contents = _local_files(*local)
        else:
            assert origin.revision is not None
            contents = _git_files(origin.location, origin.revision, work)
        staged = work / "distribution"
        staged.mkdir(mode=0o700)
        yield _materialize(staged, origin, contents)
