"""Capture authorized working files and compute a diff without touching the checkout index."""

import os
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from factory.runtime.workflow_core import Invalid, digest, relative, require


def git(
    repo: Path,
    *args: str,
    data: bytes | None = None,
    index: str | None = None,
    objects: Path | None = None,
) -> bytes:
    env = dict(os.environ)
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_COMMON_DIR",
    ):
        env.pop(name, None)
    if index:
        env["GIT_INDEX_FILE"] = index
    config = []
    if objects is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
        # Scratch index operations must not update the repository or invoke its hooks.
        config = [
            "-c",
            "core.splitIndex=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={objects.parent / 'no-hooks'}",
        ]
    completed = subprocess.run(
        ["git", "-C", str(repo), *config, *args],
        input=data,
        capture_output=True,
        check=False,
        env=env,
        timeout=90,
    )
    require(
        completed.returncode == 0,
        f"git {args[0]}: {completed.stderr.decode(errors='replace').strip()}",
    )
    return completed.stdout


def optional_git(repo: Path, *args: str) -> str | None:
    try:
        return git(repo, *args).decode().strip() or None
    except Invalid, FileNotFoundError:
        return None


def capture(repo: Path, files: list[str], storage: Path) -> dict[str, dict[str, str]]:
    storage.mkdir(parents=True, exist_ok=True)
    result = {}
    for name in sorted(set(files)):
        path = relative(repo, name)
        require(not path.is_dir(), "Select exact files within the approved scope")
        if not path.exists():
            result[name] = {"sha256": "DELETED", "mode": "absent"}
            continue
        require(path.is_file(), "Snapshot requires regular files")
        data = path.read_bytes()
        stamp = digest(data)
        blob = storage / stamp
        if not blob.exists():
            from tempfile import NamedTemporaryFile

            with NamedTemporaryFile(dir=storage, delete=False) as tmp:
                tmp.write(data)
            os.replace(tmp.name, blob)
        require(digest(blob.read_bytes()) == stamp, "Stored comparison input changed")
        result[name] = {
            "sha256": stamp,
            "mode": "100755" if path.stat().st_mode & stat.S_IXUSR else "100644",
        }
    return result


def _overlay(
    repo: Path, snapshot: dict[str, dict[str, str]], storage: Path, index: str, objects: Path
) -> str:
    for name, file in sorted(snapshot.items()):
        relative(repo, name)
        if file["mode"] == "absent":
            git(repo, "update-index", "--force-remove", "--", name, index=index, objects=objects)
            continue
        data = (storage / file["sha256"]).read_bytes()
        require(digest(data) == file["sha256"], "Stored comparison input changed")
        blob = (
            git(repo, "hash-object", "-w", "--stdin", data=data, objects=objects).decode().strip()
        )
        git(
            repo,
            "update-index",
            "--add",
            "--cacheinfo",
            file["mode"],
            blob,
            name,
            index=index,
            objects=objects,
        )
    return git(repo, "write-tree", index=index, objects=objects).decode().strip()


def diff(
    repo: Path,
    base: str | None,
    before: dict[str, dict[str, str]],
    after: dict[str, dict[str, str]],
    storage: Path,
) -> bytes:
    require(before.keys() == after.keys(), "Comparison must cover the same exact paths")
    with TemporaryDirectory() as scratch:
        index = str(Path(scratch) / "index")
        objects = Path(scratch) / "objects"
        info = objects / "info"
        info.mkdir(parents=True)
        if base is None:
            # A local handoff needs only the two captured editions, even before the first commit.
            object_format = optional_git(repo, "rev-parse", "--show-object-format") or "sha1"
            repo = Path(scratch) / "empty"
            repo.mkdir()
            git(repo, "init", "--quiet", f"--object-format={object_format}")
            git(repo, "read-tree", "--empty", index=index, objects=objects)
        else:
            # The repository supplies the base tree but receives no scratch blobs or trees.
            base_objects = git(
                repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
            ).rstrip(b"\r\n")
            quoted = (
                base_objects.replace(b"\\", b"\\\\")
                .replace(b'"', b'\\"')
                .replace(b"\r", b"\\r")
                .replace(b"\n", b"\\n")
            )
            (info / "alternates").write_bytes(b'"' + quoted + b'"\n')
            git(repo, "read-tree", base, index=index, objects=objects)
        old = _overlay(repo, before, storage, index, objects)
        new = _overlay(repo, after, storage, index, objects)
        return trees_diff(repo, old, new, objects=objects)


def trees_diff(repo: Path, old: str, new: str, *, objects: Path | None = None) -> bytes:
    return git(
        repo,
        "-c",
        "core.quotePath=true",
        "diff",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--binary",
        "--full-index",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        old,
        new,
        "--",
        objects=objects,
    )
