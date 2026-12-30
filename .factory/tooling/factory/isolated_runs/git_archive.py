"""Capture and verify isolated Git results without changing any checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, BinaryIO, Final
from zipfile import ZipFile

from factory.git_environment import checkout_environment

if TYPE_CHECKING:
    from factory.isolated_runs.docker import Container, DockerAdapter
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter, SandboxResource

BUNDLE_NAME: Final = "result.bundle"
INPUT_REF = "refs/factory/input/base"
_BASE = "refs/factory/archive/base"
_RESULT = "refs/factory/archive/result"
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REMOTE_TEMP = re.compile(r"/tmp/overfactory-git\.[A-Za-z0-9]{10}")
_SANDBOX_TEMP = re.compile(r"/factory-run/overfactory-git\.[A-Za-z0-9]{10}")
_CAPTURE_WORKER = "capture.pyz"
_ENV_EXAMPLE = ".factory/.env.example"
# Git blob IDs of the shipped template, whose credential assignments are all empty.
_ENV_EXAMPLE_BLOBS = {
    "sha1": "6af106be091647fddc73176661128a2c22097e54",
    "sha256": "0db17d6534a4a127bef6bc4b7a724111f12120a2db28b2e7b1c9898f2481622a",
}
_BASE_HISTORY = (
    "--format=",
    "-z",
    "--root",
    "--full-history",
    "--no-renames",
    "--ignore-submodules=none",
    "-m",
)
_SECRET_PATHS = (
    "**/.env",
    "**/.env.*",
    "**/*.key",
    "**/*.pem",
    "**/*.p12",
    "**/*.pfx",
    "**/.ssh/**",
    "**/.netrc",
    "**/.git-credentials",
    "**/.codex/auth.json",
    "**/.claude/.credentials.json",
    "**/.config/gh/hosts.yml",
    "**/.docker/config.json",
    "**/.factory/hosts.local.yaml",
    "**/.factory/ca/**",
)


class GitArchiveError(ValueError):
    """The input or Git archive could not be verified."""


@dataclass(frozen=True)
class PrivateGitBase:
    original_head: str
    tree_sha: str


@dataclass(frozen=True)
class GitArchive:
    base_sha: str
    result_sha: str
    tree_sha: str
    bundle_sha256: str
    accepted_sha: str | None
    private_base: PrivateGitBase | None = None


@dataclass(frozen=True)
class RetainedGit:
    base_sha: str
    base_tree_sha: str
    result_sha: str
    tree_sha: str
    accepted_sha: str | None
    private_base: PrivateGitBase | None = None


def _git_invocation(
    root: Path,
    arguments: tuple[str, ...],
    *,
    extra_env: dict[str, str] | None = None,
    allow_hooks: bool = False,
) -> tuple[list[str], dict[str, str]]:
    hook_config = [] if allow_hooks else ["-c", "core.hooksPath=/dev/null"]
    return (
        ["git", "--no-replace-objects", *hook_config, "-C", str(root), *arguments],
        {**checkout_environment(), "GIT_NO_LAZY_FETCH": "1", **(extra_env or {})},
    )


def _git(
    root: Path,
    *arguments: str,
    extra_env: dict[str, str] | None = None,
    allow_failure: bool = False,
    allow_hooks: bool = False,
    input_text: str | None = None,
    input_file: BinaryIO | None = None,
    output_file: BinaryIO | None = None,
) -> subprocess.CompletedProcess[str]:
    command, environment = _git_invocation(
        root, arguments, extra_env=extra_env, allow_hooks=allow_hooks
    )
    try:
        result = subprocess.run(
            command,
            env=environment,
            encoding="utf-8",
            errors="surrogateescape",
            input=input_text,
            stdin=input_file,
            stdout=output_file if output_file is not None else subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise GitArchiveError(f"Git executable unavailable: {exc.strerror}") from exc
    if result.returncode and not allow_failure:
        raise GitArchiveError(f"Git {arguments[0]} failed: {result.stderr.strip()[-2000:]}")
    return result


def _object_id(value: str) -> str:
    if _SHA.fullmatch(value) is None:
        raise GitArchiveError("Expected a full Git object SHA")
    return value


def _object_format(sha: str) -> str:
    return "sha1" if len(_object_id(sha)) == 40 else "sha256"


def _commit(root: Path, sha: str) -> str:
    resolved = _git(root, "rev-parse", "--verify", f"{_object_id(sha)}^{{commit}}").stdout.strip()
    if resolved != sha:
        raise GitArchiveError("Expected a commit object at the recorded SHA")
    return resolved


def _tree(root: Path, sha: str) -> str:
    return _object_id(_git(root, "rev-parse", "--verify", f"{sha}^{{tree}}").stdout.strip())


def _assert_base(root: Path, base_sha: str, result_sha: str) -> None:
    if _git(
        root,
        "merge-base",
        "--is-ancestor",
        base_sha,
        result_sha,
        extra_env={"GIT_GRAFT_FILE": os.devnull},
        allow_failure=True,
    ).returncode:
        raise GitArchiveError("Git result does not descend from the recorded base")


def _secret_path(path: str) -> bool:
    """Recognize credential paths without reading their contents."""
    # The leading slash lets the same glob match files both at the root and beneath it.
    return any(
        PurePosixPath(f"/{path.lower()}").full_match(f"/{pattern}") for pattern in _SECRET_PATHS
    )


def _assert_no_credential_files(root: Path, base_sha: str, result_sha: str) -> None:
    changed = _git(
        root,
        "log",
        "--format=",
        "--name-only",
        "-z",
        "--no-renames",
        "-m",
        f"{base_sha}..{result_sha}",
        "--",
        extra_env={"GIT_GRAFT_FILE": os.devnull},
    ).stdout
    if any(_secret_path(path) for path in changed.split("\0") if path):
        raise GitArchiveError("Git result contains a credential path in its new commit history")


def untracked_outputs(
    root: Path,
    scope: frozenset[str],
    *,
    env: dict[str, str] | None = None,
) -> frozenset[str]:
    """Find exact owned untracked paths independently of checkout ignore rules."""
    if not scope:
        return frozenset()
    paths = _git(
        root,
        "--literal-pathspecs",
        "ls-files",
        "--others",
        "-z",
        "--",
        *sorted(scope),
        extra_env=env,
    )
    return scope.intersection(paths.stdout.split("\0"))


def _capture_scope(
    scope: tuple[str, ...] | None, excluded: frozenset[str]
) -> frozenset[str] | None:
    if scope is None:
        return None
    for name in (*scope, *excluded):
        parts = PurePosixPath(name).parts
        if (
            not parts
            or any(part.lower() in {".", "..", ".git"} for part in parts)
            or name != "/".join(parts)
            or name.startswith("/")
            or "\\" in name
            or "\0" in name
        ):
            raise GitArchiveError("Git capture received an invalid output path")
    return frozenset(name for name in scope if name not in excluded and not _secret_path(name))


def _assert_output_delta(
    root: Path, base: str, result: str, scope: tuple[str, ...] | None, excluded: frozenset[str]
) -> None:
    allowed = _capture_scope(scope, excluded)
    if allowed is None:
        return
    paths = _git(
        root, "diff-tree", "-r", "--no-renames", "--name-only", "-z", base, result, "--"
    ).stdout
    if not frozenset(path for path in paths.split("\0") if path) <= allowed:
        raise GitArchiveError("Git result changes paths outside its authorized output scope")


def _working_snapshot(
    root: Path,
    base_sha: str,
    temp: Path,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
    *,
    objects: dict[str, str] | None = None,
) -> str:
    environment = {
        **(objects or {}),
        "GIT_INDEX_FILE": str(temp / "snapshot.index"),
        "GIT_AUTHOR_NAME": "OverFactory",
        "GIT_AUTHOR_EMAIL": "archive@overfactory.invalid",
        "GIT_COMMITTER_NAME": "OverFactory",
        "GIT_COMMITTER_EMAIL": "archive@overfactory.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    allowed = _capture_scope(scope, excluded)
    if allowed is None:
        raise GitArchiveError("Git recovery requires verified output scope")
    _git(root, "read-tree", base_sha, extra_env=environment)
    diff = _git(
        root,
        "-c",
        "core.filemode=true",
        "diff",
        "--name-only",
        "--no-renames",
        "--ignore-submodules=none",
        "-z",
        base_sha,
        "--",
        extra_env=environment,
    ).stdout
    selected = allowed.intersection(diff.split("\0")).union(
        untracked_outputs(root, allowed, env=environment)
    )
    present = {
        path
        for path in selected
        if not any(
            parent.is_symlink()
            for parent in (root / path).parents
            if parent != root and parent.is_relative_to(root)
        )
        and ((root / path).is_symlink() or (root / path).is_file())
    }
    removed = selected - present
    if removed:
        _git(root, "update-index", "--force-remove", "--", *sorted(removed), extra_env=environment)
    if present:
        paths = temp / "snapshot-paths"
        paths.write_bytes(os.fsencode("\0".join(sorted(present)) + "\0"))
        _git(
            root,
            "-c",
            "core.filemode=true",
            "add",
            "--force",
            "--all",
            f"--pathspec-from-file={paths}",
            "--pathspec-file-nul",
            extra_env=environment,
        )
    tree = _git(root, "write-tree", extra_env=environment).stdout.strip()
    return _object_id(
        _git(
            root,
            "commit-tree",
            _object_id(tree),
            "-p",
            base_sha,
            "-m",
            "Isolated working snapshot",
            extra_env=environment,
        ).stdout.strip()
    )


def _bare(root: Path, sha: str) -> None:
    root.mkdir()
    _git(root, "init", "--bare", "--template=", f"--object-format={_object_format(sha)}")


def _known_env_example(repository: Path, sha: str, env: dict[str, str]) -> bool:
    blob = _ENV_EXAMPLE_BLOBS[_object_format(sha)]
    allowed = {("100644", blob), ("000000", "0" * len(blob))}
    raw = _git(
        repository,
        "log",
        "--raw",
        "--no-abbrev",
        *_BASE_HISTORY,
        sha,
        "--",
        _ENV_EXAMPLE,
        extra_env=env,
    ).stdout
    entries = raw.removesuffix("\0").split("\0")
    if not raw.endswith("\0") or len(entries) % 2:
        return False
    for header, path in zip(entries[::2], entries[1::2], strict=True):
        fields = header.split()
        if path != _ENV_EXAMPLE or len(fields) != 5 or not fields[0].startswith(":"):
            return False
        previous_mode, mode, previous_blob, current_blob, _ = fields
        if (previous_mode[1:], previous_blob) not in allowed or (mode, current_blob) not in allowed:
            return False
    return True


def _assert_base_history(repository: Path, sha: str, env: dict[str, str]) -> None:
    paths = _git(
        repository, "log", "--name-only", *_BASE_HISTORY, sha, "--", extra_env=env
    ).stdout.split("\0")
    private_path = any(path != _ENV_EXAMPLE and _secret_path(path) for path in paths if path)
    if private_path or (_ENV_EXAMPLE in paths and not _known_env_example(repository, sha, env)):
        raise GitArchiveError("Git base contains a private file in its reachable history")


def _nonpublic_roots(root: Path) -> set[str]:
    return set(
        _git(
            root,
            "for-each-ref",
            "--format=%(objectname)",
            "refs/factory/input/worktree/",
            "refs/factory/runs/*/recovery",
        ).stdout.splitlines()
    )


def require_public_base(root: Path, candidate: str, known: tuple[str, ...] = ()) -> None:
    """Refuse a private start, recovery-only commit, or descendant as a public input."""
    private_starts = sorted(_nonpublic_roots(root).union(known))
    if (
        private_starts
        and _git(root, "rev-parse", "--is-shallow-repository").stdout.strip() != "false"
    ):
        raise GitArchiveError("Cannot verify private ancestry in a shallow checkout")
    for private in private_starts:
        relation = _git(
            root,
            "merge-base",
            "--is-ancestor",
            _object_id(private),
            _object_id(candidate),
            extra_env={"GIT_GRAFT_FILE": os.devnull},
            allow_failure=True,
        ).returncode
        if relation == 0:
            raise GitArchiveError(
                "The proposed base descends from a private Worktree start or recovery-only snapshot"
            )
        if relation != 1:
            raise GitArchiveError("Cannot establish that the proposed base has public ancestry")


def package_base(root: Path, sha: str, destination: Path) -> str:
    """Seal one exact base with all reachable objects, forbidding private history."""
    require_public_base(root, sha)
    _commit(root, sha)
    tree = _tree(root, sha)
    with tempfile.TemporaryDirectory(prefix="factory-git-input-") as temporary:
        scratch = Path(temporary)
        origin = scratch / "origin.git"
        _bare(origin, sha)
        env = _alternate_objects(root)
        _git(origin, "update-ref", INPUT_REF, sha, extra_env=env)
        # Inspect the same ancestry the bundle will carry, without source grafts or shallow state.
        _assert_base_history(origin, sha, env)
        _git(origin, "bundle", "create", str(destination), INPUT_REF, extra_env=env)
        check = scratch / "check.git"
        _bare(check, sha)
        _git(check, "bundle", "verify", str(destination))
        advertised = _git(check, "bundle", "unbundle", str(destination)).stdout.strip()
        if advertised != f"{sha} {INPUT_REF}" or _tree(check, _commit(check, sha)) != tree:
            raise GitArchiveError("Git base package differs from its pinned commit and tree")
    return tree


def _write_bundle(
    root: Path,
    base_sha: str,
    accepted_sha: str | None,
    bundle: Path,
    *,
    scope: tuple[str, ...] | None = None,
    excluded: frozenset[str] = frozenset(),
    private_base: PrivateGitBase | None = None,
) -> GitArchive:
    base = _commit(root, base_sha)
    with tempfile.TemporaryDirectory(prefix="factory-git-export-") as temporary:
        temp = Path(temporary)
        result = (
            _commit(root, accepted_sha)
            if accepted_sha
            else _working_snapshot(root, base, temp, scope, excluded)
        )
        _assert_base(root, base, result)
        _assert_no_credential_files(root, base, result)
        _assert_output_delta(root, base, result, scope, excluded)
        tree = _tree(root, result)
    _bundle_result(root, base, result, bundle)
    return GitArchive(base, result, tree, _digest(bundle), accepted_sha, private_base)


def _bundle_result(root: Path, base: str, result: str, bundle: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="factory-git-bundle-") as temporary:
        repository = Path(temporary) / "objects.git"
        _bare(repository, base)
        environment = _alternate_objects(root)
        _git(repository, "update-ref", _BASE, base, extra_env=environment)
        _git(repository, "update-ref", _RESULT, result, extra_env=environment)
        _git(repository, "bundle", "create", str(bundle), _BASE, _RESULT, extra_env=environment)


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise GitArchiveError("Git archive bundle is unavailable")
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _write_capture_worker(target: Path) -> None:
    """Package the remote entry point and its Git environment helper only."""
    source = Path(__file__).resolve(strict=True)
    with ZipFile(target, "x") as worker:
        worker.write(source, "__main__.py")
        worker.writestr("factory/__init__.py", "")
        worker.write(source.parents[1] / "git_environment.py", "factory/git_environment.py")


def _capture_arguments(
    base: str,
    accepted: str | None,
    output: str,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> tuple[str, str, str, str]:
    return base, accepted or "", output, json.dumps((scope, sorted(excluded)))


def _read_capture_scope(raw: str) -> tuple[tuple[str, ...] | None, frozenset[str]]:
    scope, excluded = json.loads(raw)
    if (
        (
            scope is not None
            and (not isinstance(scope, list) or any(not isinstance(path, str) for path in scope))
        )
        or not isinstance(excluded, list)
        or any(not isinstance(path, str) for path in excluded)
    ):
        raise GitArchiveError("Invalid Git capture output scope")
    return tuple(scope) if scope is not None else None, frozenset(excluded)


def _capture_docker(
    docker: tuple[DockerAdapter, Container],
    base_sha: str,
    accepted_sha: str | None,
    bundle: Path,
    scratch: Path | None = None,
    *,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> GitArchive:
    adapter, resource = docker
    if scratch is not None:
        from factory.isolated_runs.docker import SCRATCH

        with tempfile.TemporaryDirectory(prefix="git-export-", dir=scratch) as transfer:
            local = Path(transfer)
            local_worker = local / _CAPTURE_WORKER
            local_bundle = local / BUNDLE_NAME
            if resource.runtime_sha256 is None:
                _write_capture_worker(local_worker)
            remote = f"{SCRATCH}/{local.name}"
            evidence = _docker_export(
                adapter,
                resource,
                base_sha,
                accepted_sha,
                f"{remote}/{local_worker.name}",
                f"{remote}/{BUNDLE_NAME}",
                scope=scope,
                excluded=excluded,
            )
            if _digest(local_bundle) != evidence.bundle_sha256:
                raise GitArchiveError("Docker Git export differs from its receipt")
            shutil.copyfile(local_bundle, bundle)
            return evidence
    temporary = adapter.call(resource, ("mktemp", "-d", "/tmp/overfactory-git.XXXXXXXXXX")).strip()
    if _REMOTE_TEMP.fullmatch(temporary) is None:
        raise GitArchiveError("Docker returned an invalid temporary export path")
    worker = f"{temporary}/{_CAPTURE_WORKER}"
    remote_bundle = f"{temporary}/{BUNDLE_NAME}"
    try:
        if resource.runtime_sha256 is None:
            local_worker = bundle.with_name(_CAPTURE_WORKER)
            _write_capture_worker(local_worker)
            adapter.upload(resource, local_worker, worker)
        evidence = _docker_export(
            adapter,
            resource,
            base_sha,
            accepted_sha,
            worker,
            remote_bundle,
            scope=scope,
            excluded=excluded,
        )
        adapter.download(resource, remote_bundle, bundle)
        return evidence
    finally:
        adapter.call(
            resource,
            (
                "sh",
                "-c",
                'rm -f -- "$1" "$2" && rmdir -- "$3"',
                "sh",
                worker,
                remote_bundle,
                temporary,
            ),
        )


def _docker_export(
    adapter: DockerAdapter,
    resource: Container,
    base_sha: str,
    accepted_sha: str | None,
    worker: str,
    remote_bundle: str,
    *,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> GitArchive:
    arguments = _capture_arguments(base_sha, accepted_sha, remote_bundle, scope, excluded)
    if resource.runtime_sha256 is not None:
        output = adapter.call_runtime(resource, "factory.isolated_runs.git_archive", *arguments)
    else:
        output = adapter.call(resource, ("python3.14", "-I", worker, *arguments))
    try:
        evidence = GitArchive(**json.loads(output))
    except (TypeError, ValueError) as exc:
        raise GitArchiveError("Docker returned an invalid Git export receipt") from exc
    if evidence.base_sha != base_sha or evidence.accepted_sha != accepted_sha:
        raise GitArchiveError("Docker Git export differs from the recorded result")
    return evidence


def _capture_sandbox(
    sandbox: tuple[OpenSandboxAdapter, SandboxResource],
    base_sha: str,
    accepted_sha: str | None,
    bundle: Path,
    *,
    runtime_sha256: str | None = None,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> GitArchive:
    adapter, resource = sandbox
    temporary = adapter.call(
        resource, ("mktemp", "-d", "/factory-run/overfactory-git.XXXXXXXXXX")
    ).strip()
    if _SANDBOX_TEMP.fullmatch(temporary) is None:
        raise GitArchiveError("OpenSandbox returned an invalid Git export directory")
    worker = f"{temporary}/{_CAPTURE_WORKER}"
    remote_bundle = f"{temporary}/{BUNDLE_NAME}"
    try:
        if runtime_sha256 is not None:
            from factory.isolated_runs.docker import SCRATCH
            from factory.isolated_runs.opensandbox_transfer import runtime_receiver_command

            argv = runtime_receiver_command(
                runtime_sha256,
                "--detached-runtime",
                runtime_sha256,
                "export-git",
                SCRATCH,
                base_sha,
                accepted_sha or "",
                remote_bundle,
                installed=True,
            )
        else:
            local_worker = bundle.with_name(_CAPTURE_WORKER)
            _write_capture_worker(local_worker)
            adapter.upload(resource, local_worker, worker)
            argv = (
                ".factory/.venv/bin/python",
                "-I",
                worker,
                *_capture_arguments(base_sha, accepted_sha, remote_bundle, scope, excluded),
            )
        output = adapter.call(resource, argv, timeout=120)
        try:
            evidence = GitArchive(**json.loads(output))
        except TypeError, ValueError:
            raise GitArchiveError("OpenSandbox returned an invalid Git export receipt") from None
        if evidence.base_sha != base_sha or evidence.accepted_sha != accepted_sha:
            raise GitArchiveError("OpenSandbox Git export differs from the recorded result")
        adapter.download(resource, remote_bundle, bundle)
        return evidence
    finally:
        adapter.call(
            resource,
            (
                "sh",
                "-ec",
                'rm -f -- "$1" "$2" && rmdir -- "$3"',
                "sh",
                worker,
                remote_bundle,
                temporary,
            ),
        )


def _verify_bundle(
    bundle: Path,
    evidence: GitArchive,
    *,
    scope: tuple[str, ...] | None = None,
    excluded: frozenset[str] = frozenset(),
) -> None:
    with tempfile.TemporaryDirectory(prefix="factory-git-verify-") as temporary:
        _read_verified_bundle(Path(temporary) / "verify.git", bundle, evidence, scope, excluded)


def _read_verified_bundle(
    clean: Path,
    bundle: Path,
    evidence: GitArchive,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> RetainedGit:
    if _digest(bundle) != evidence.bundle_sha256:
        raise GitArchiveError("Git archive bundle hash disagrees with its receipt")
    _bare(clean, evidence.base_sha)
    _git(clean, "bundle", "verify", str(bundle))
    advertised = _git(clean, "bundle", "unbundle", str(bundle)).stdout.splitlines()
    if sorted(advertised) != sorted(
        (f"{evidence.base_sha} {_BASE}", f"{evidence.result_sha} {_RESULT}")
    ):
        raise GitArchiveError("Git archive references disagree with its receipt")
    return _verified_git(
        clean,
        evidence.base_sha,
        evidence.result_sha,
        evidence.accepted_sha,
        evidence.tree_sha,
        evidence.private_base,
        scope,
        excluded,
    )


def _assert_child(root: Path, parent: str, child: str) -> None:
    ancestry = _git(
        root,
        "rev-list",
        "--parents",
        "-n",
        "1",
        child,
        extra_env={"GIT_GRAFT_FILE": os.devnull},
    ).stdout.split()
    if ancestry != [child, parent]:
        raise GitArchiveError("Git archive commit is not the direct child of its recorded parent")


def _verified_git(
    root: Path,
    base: str,
    result: str,
    accepted: str | None,
    tree: str,
    private: PrivateGitBase | None,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> RetainedGit:
    if accepted is not None and accepted != result:
        raise GitArchiveError("Git archive result differs from the accepted SHA")
    _commit(root, base)
    _commit(root, result)
    if accepted is None:
        _assert_child(root, base, result)
    else:
        _assert_base(root, base, result)
    _assert_output_delta(root, base, result, scope, excluded)
    if _tree(root, result) != tree:
        raise GitArchiveError("Git archive tree disagrees with its receipt")
    _assert_no_credential_files(root, base, result)
    base_tree = _tree(root, base)
    if private is not None:
        _commit(root, private.original_head)
        _assert_child(root, private.original_head, base)
        if base_tree != private.tree_sha:
            raise GitArchiveError("Private Worktree input tree differs from its receipt")
        if result != base:
            _assert_child(root, base, result)
    _require_reachable(root, base, result)
    return RetainedGit(base, base_tree, result, tree, accepted, private)


def _check_object_stream(stream: IO[bytes], commits: tuple[str, ...]) -> bool:
    """Recompute Git IDs from the canonical header and exact, unfiltered bytes."""
    algorithm = _object_format(commits[0])
    pending = {commit.encode("ascii") for commit in commits}
    while header := stream.readline(128):
        match = re.fullmatch(rb"([0-9a-f]+) (commit|tree|blob) ([0-9]+)\n", header)
        if match is None:
            raise GitArchiveError("Git object is missing or unreadable")
        oid, kind, size = match.groups()
        digest = hashlib.new(algorithm, kind + b" " + size + b"\0")
        remaining = int(size)
        while remaining:
            block = stream.read(min(remaining, 128 * 1024))
            if not block:
                raise GitArchiveError("Git object content ended prematurely")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1) != b"\n" or digest.hexdigest().encode("ascii") != oid:
            raise GitArchiveError("Git object content differs from its recorded identity")
        if kind == b"commit":
            pending.discard(oid)
    return not pending


def _require_reachable(root: Path, *commits: str) -> None:
    # Walk only the recorded history. A reachable object may still be corrupt on disk.
    walk, env = _git_invocation(
        root,
        (
            "-c",
            "core.commitGraph=false",
            "rev-list",
            "--objects",
            "--no-object-names",
            "--missing=error",
            *commits,
        ),
        extra_env={"GIT_GRAFT_FILE": os.devnull},
    )
    read, _ = _git_invocation(root, ("cat-file", "--batch", "--buffer"))
    try:
        with (
            subprocess.Popen(
                walk, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            ) as listing,
            subprocess.Popen(
                read,
                env=env,
                stdin=listing.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as objects,
        ):
            assert listing.stdout is not None and objects.stdout is not None
            listing.stdout.close()
            complete = _check_object_stream(objects.stdout, commits)
    except OSError as exc:
        raise GitArchiveError("Git object verification I/O failed") from exc
    if listing.returncode:
        raise GitArchiveError(
            "Git rev-list failed while checking for missing blobs and other objects"
        )
    if objects.returncode or not complete:
        raise GitArchiveError("Git object verification did not complete")


def capture_git(
    root: Path,
    run_id: str,
    base_sha: str,
    accepted_sha: str | None,
    archive: Path,
    *,
    docker: tuple[DockerAdapter, Container] | None = None,
    docker_scratch: Path | None = None,
    sandbox: tuple[OpenSandboxAdapter, SandboxResource] | None = None,
    sandbox_runtime_sha256: str | None = None,
    scope: tuple[str, ...] | None = None,
    excluded: frozenset[str] = frozenset(),
    private_base: PrivateGitBase | None = None,
) -> GitArchive:
    """Write a self-contained Git bundle and verify it in an empty host repository."""
    from factory.runtime.workflow_core import lock

    if accepted_sha is None and scope is None:
        raise GitArchiveError("Git recovery requires verified output scope")
    if private_base is not None:
        expected = _private_ref(run_id)
        if (
            docker is not None
            or sandbox is not None
            or (_git(root, "rev-parse", "--verify", expected).stdout.strip() != base_sha)
        ):
            raise GitArchiveError("Private Worktree base is not pinned to this local run")
    elif docker is None and sandbox is None:
        require_public_base(root, base_sha)
        if accepted_sha is not None:
            require_public_base(root, accepted_sha)
    if docker is not None and docker[1].run_id != run_id:
        raise GitArchiveError("Docker run ID disagrees with the Git archive request")
    if sandbox is not None and sandbox[1].run_id != run_id:
        raise GitArchiveError("OpenSandbox run ID disagrees with the Git archive request")
    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    if archive.is_symlink():
        raise GitArchiveError("Git archive directory may not be a symlink")
    destination = archive.resolve(strict=True) / BUNDLE_NAME
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=destination.parent) as temporary:
        bundle = Path(temporary) / BUNDLE_NAME
        if sandbox is not None:
            evidence = _capture_sandbox(
                sandbox,
                base_sha,
                accepted_sha,
                bundle,
                runtime_sha256=sandbox_runtime_sha256,
                scope=scope,
                excluded=excluded,
            )
        elif docker is not None:
            evidence = _capture_docker(
                docker,
                base_sha,
                accepted_sha,
                bundle,
                scratch=docker_scratch,
                scope=scope,
                excluded=excluded,
            )
        else:
            evidence = _write_bundle(
                root,
                base_sha,
                accepted_sha,
                bundle,
                scope=scope,
                excluded=excluded,
                private_base=private_base,
            )
        _verify_bundle(bundle, evidence, scope=scope, excluded=excluded)
        with bundle.open("rb") as stream:
            os.fsync(stream.fileno())
        with lock(destination.parent / ".bundle.lock", wait=True):
            if os.path.lexists(destination):
                existing = replace(evidence, bundle_sha256=_digest(destination))
                _verify_bundle(destination, existing, scope=scope, excluded=excluded)
                return existing
            os.replace(bundle, destination)
            if os.name == "posix":
                directory_fd = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        return evidence


def verify_git_archive(archive: Path, evidence: GitArchive) -> None:
    _verify_bundle(archive.resolve(strict=True) / BUNDLE_NAME, evidence)


def _check_run_id(run_id: str) -> None:
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", run_id) is None:
        raise GitArchiveError("Invalid isolated run ID")


def _private_ref(run_id: str) -> str:
    _check_run_id(run_id)
    return f"refs/factory/input/worktree/{run_id}"


def _pin(root: Path, ref: str, sha: str) -> None:
    _git(root, "check-ref-format", ref)
    _commit(root, sha)
    if _direct_ref(root, ref) == sha:
        return
    _git(root, "update-ref", "--no-deref", ref, sha, "0" * len(sha))


def restore_git_archive(root: Path, run_id: str, archive: Path, evidence: GitArchive) -> str:
    """Restore the verified accepted commit and pin it under the run's internal Git ref."""
    sha = evidence.accepted_sha
    if sha is None:
        raise GitArchiveError("Run has no accepted commit to restore")
    _check_run_id(run_id)
    bundle = archive.resolve(strict=True) / BUNDLE_NAME
    _verify_bundle(bundle, evidence)
    _git(root, "bundle", "unbundle", str(bundle))
    if evidence.private_base is not None:
        _pin(root, _private_ref(run_id), evidence.base_sha)
    _pin(root, f"refs/factory/runs/{run_id}/accepted", sha)
    return sha


def _direct_ref(root: Path, ref: str) -> str | None:
    symbolic = _git(root, "symbolic-ref", "--quiet", "--no-recurse", ref, allow_failure=True)
    if symbolic.returncode == 0:
        raise GitArchiveError("Git retention requires a direct ref")
    if symbolic.returncode != 1 or symbolic.stderr:
        raise GitArchiveError("Cannot inspect Git retention ref")
    existing = _git(root, "rev-parse", "--verify", "-q", ref, allow_failure=True)
    if existing.returncode not in {0, 1} or existing.stderr:
        raise GitArchiveError("Cannot inspect Git retention ref")
    return None if existing.returncode else _object_id(existing.stdout.strip())


def verify_accepted_ref(root: Path, run_id: str, accepted_sha: str) -> None:
    """Fence the direct result ref after the caller verifies the full receipt."""
    _check_run_id(run_id)
    if _direct_ref(root, f"refs/factory/runs/{run_id}/accepted") != accepted_sha:
        raise GitArchiveError("Git retention ref is missing or changed before admission")


def _object_directory(root: Path) -> Path:
    return Path(
        _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.rstrip(
            "\n"
        )
    )


def _alternate_objects(root: Path) -> dict[str, str]:
    # Git splits unquoted alternates on the platform path-list separator.
    path = str(_object_directory(root)).replace("\\", "\\\\").replace('"', r"\"")
    return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{path}"'}


def _require_self_contained(root: Path) -> None:
    objects = _object_directory(root)
    try:
        (objects / "info" / "alternates").lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise GitArchiveError("Cannot inspect project Git alternates") from exc
    else:
        raise GitArchiveError("Git retention requires a self-contained project object store")
    try:
        promisor_pack = any(
            path.name.endswith(".promisor") for path in (objects / "pack").iterdir()
        )
    except FileNotFoundError:
        promisor_pack = False
    except OSError as exc:
        raise GitArchiveError("Cannot inspect project Git packs") from exc
    shallow = _git(root, "rev-parse", "--is-shallow-repository").stdout.strip()
    extension = _git(root, "config", "--get", "extensions.partialClone", allow_failure=True)
    remotes = _git(
        root,
        "config",
        "--null",
        "--type=bool",
        "--get-regexp",
        r"^remote\..+\.promisor$",
        allow_failure=True,
    )
    values = [record.rpartition("\n")[2] for record in remotes.stdout.split("\0") if record]
    if (
        shallow not in {"true", "false"}
        or extension.returncode not in {0, 1}
        or remotes.returncode not in {0, 1}
        or any(value not in {"true", "false"} for value in values)
    ):
        raise GitArchiveError("Cannot inspect project Git object store")
    if shallow == "true" or promisor_pack or extension.returncode == 0 or "true" in values:
        raise GitArchiveError("Git retention requires a self-contained project object store")


def verify_owner_git_base(root: Path, base_sha: str, *, tree_sha: str | None = None) -> str:
    """Check the project's offline Git custody and the complete approved base before retention."""
    _require_self_contained(root)
    actual = _tree(root, _commit(root, base_sha))
    if tree_sha is not None and actual != tree_sha:
        raise GitArchiveError("Retained Git base differs from the approved project base")
    _require_reachable(root, base_sha)
    return actual


def _retained_ref_edits(
    root: Path,
    run_id: str,
    evidence: RetainedGit,
    *,
    create_missing: bool,
) -> list[str]:
    _check_run_id(run_id)
    prefix = f"refs/factory/runs/{run_id}"
    outcome = "accepted" if evidence.accepted_sha is not None else "recovery"
    opposite = "recovery" if outcome == "accepted" else "accepted"
    base_ref = _private_ref(run_id) if evidence.private_base is not None else f"{prefix}/base"
    absolute = "0" * len(evidence.base_sha)
    expected = {
        base_ref: evidence.base_sha,
        f"{prefix}/{opposite}": None,
        f"{prefix}/{outcome}": evidence.result_sha,
    }
    if evidence.private_base is not None:
        expected[f"{prefix}/base"] = None
    edits = []
    for ref, sha in expected.items():
        actual = _direct_ref(root, ref)
        if actual == sha:
            edits.append(f"verify {ref} {sha or absolute}")
        elif create_missing and actual is None and sha is not None and ref != _private_ref(run_id):
            edits.append(f"create {ref} {sha}")
        else:
            raise GitArchiveError(
                "Git retention ref is missing, changed, or conflicts with its outcome"
            )
    return edits


def _ref_exchange(child: subprocess.Popen[str], request: str, acknowledgement: str) -> None:
    assert child.stdin is not None and child.stdout is not None
    child.stdin.write(request)
    child.stdin.flush()
    if child.stdout.readline() != f"{acknowledgement}: ok\n":
        raise GitArchiveError(f"Git retention did not acknowledge {acknowledgement}")


def _commit_retained_refs(root: Path, run_id: str, evidence: RetainedGit, edits: list[str]) -> None:
    command, environment = _git_invocation(root, ("update-ref", "--no-deref", "--stdin"))
    try:
        with subprocess.Popen(
            command,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="surrogateescape",
        ) as child:
            assert child.stdin is not None
            try:
                _ref_exchange(child, "start\n", "start")
                _ref_exchange(child, "\n".join([*edits, "prepare", ""]), "prepare")
                try:
                    if _retained_ref_edits(root, run_id, evidence, create_missing=True) != edits:
                        raise GitArchiveError("Git retention refs changed during prepare")
                except BaseException:
                    with suppress(OSError, GitArchiveError):
                        _ref_exchange(child, "abort\n", "abort")
                    raise
                _ref_exchange(child, "commit\n", "commit")
            finally:
                with suppress(OSError):
                    child.stdin.close()
                child.wait()
            if child.returncode:
                raise GitArchiveError("Git retention ref transaction did not exit successfully")
    except OSError as exc:
        raise GitArchiveError("Git retention ref transaction I/O failed") from exc
    _retained_ref_edits(root, run_id, evidence, create_missing=False)


def _pack(
    root: Path,
    path: Path,
    base: str,
    result: str,
    *,
    env: dict[str, str] | None = None,
    include_base: bool = True,
) -> None:
    base_revision = base if include_base else f"^{base}"
    with path.open("wb") as output:
        _git(
            root,
            "pack-objects",
            "--revs",
            "--stdout",
            "--no-reuse-delta",
            input_text=f"{base_revision}\n{result}\n",
            output_file=output,
            extra_env={"GIT_GRAFT_FILE": os.devnull, **(env or {})},
        )


def _import_pack(root: Path, path: Path) -> None:
    with path.open("rb") as stream:
        _git(root, "index-pack", "--stdin", "--strict", input_file=stream)


def _has_result_commit(root: Path, sha: str) -> bool:
    oid = _object_id(sha)
    result = _git(
        root, "cat-file", "--batch-check=%(objectname) %(objecttype)", input_text=f"{oid}\n"
    )
    if result.stderr or result.stdout not in {f"{oid} commit\n", f"{oid} missing\n"}:
        raise GitArchiveError("Cannot establish whether the Git result commit is present")
    return result.stdout == f"{oid} commit\n"


def _retain_verified(
    root: Path,
    run_id: str,
    clean: Path,
    evidence: RetainedGit,
    pack: Path,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str],
) -> RetainedGit:
    verify_owner_git_base(root, evidence.base_sha, tree_sha=evidence.base_tree_sha)
    if evidence.private_base is None:
        require_public_base(root, evidence.base_sha)
        if evidence.accepted_sha is not None:
            public_ancestry = _git(clean, "rev-list", evidence.accepted_sha).stdout.splitlines()
            if _nonpublic_roots(root).intersection(public_ancestry):
                raise GitArchiveError("Git result contains private or recovery-only history")
    else:
        if _direct_ref(root, _private_ref(run_id)) != evidence.base_sha:
            raise GitArchiveError("Private Worktree base is not pinned to this local run")
    edits = _retained_ref_edits(root, run_id, evidence, create_missing=True)
    outcome = "accepted" if evidence.accepted_sha is not None else "recovery"
    new_result = f"create refs/factory/runs/{run_id}/{outcome} {evidence.result_sha}"
    if (
        new_result in edits
        and evidence.result_sha != evidence.base_sha
        and not _has_result_commit(root, evidence.result_sha)
    ):
        _pack(clean, pack, evidence.base_sha, evidence.result_sha, include_base=False)
        _import_pack(root, pack)
    actual = _verified_git(
        root,
        evidence.base_sha,
        evidence.result_sha,
        evidence.accepted_sha,
        evidence.tree_sha,
        evidence.private_base,
        scope,
        excluded,
    )
    if actual != evidence:
        raise GitArchiveError("Retained Git base tree disagrees with its receipt")
    _commit_retained_refs(root, run_id, evidence, edits)
    return actual


def retain_git_bundle(
    root: Path,
    run_id: str,
    bundle: Path,
    evidence: GitArchive,
    *,
    base_sha: str,
    accepted_sha: str | None,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str] = frozenset(),
) -> RetainedGit:
    """Validate a received bundle in quarantine, then retain only its verified roots."""
    _check_run_id(run_id)
    _require_self_contained(root)
    if evidence.base_sha != base_sha or evidence.accepted_sha != accepted_sha:
        raise GitArchiveError("Git transport disagrees with the approved base or result")
    if evidence.private_base is not None:
        raise GitArchiveError("Private Worktree bases cannot be accepted from a transport")
    if accepted_sha is None and scope is None:
        raise GitArchiveError("Git recovery requires verified output scope")
    with tempfile.TemporaryDirectory(prefix="factory-git-retain-") as temporary:
        clean = Path(temporary) / "verify.git"
        retained = _read_verified_bundle(clean, bundle, evidence, scope, excluded)
        pack = Path(temporary) / "verified.pack"
        return _retain_verified(root, run_id, clean, retained, pack, scope, excluded)


def retain_local_git(
    root: Path,
    run_id: str,
    source: Path,
    base_sha: str,
    accepted_sha: str | None,
    *,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str] = frozenset(),
    private_base: PrivateGitBase | None = None,
) -> RetainedGit:
    """Retain a local result without creating a bundle or changing the worker index."""
    _check_run_id(run_id)
    _require_self_contained(root)
    with tempfile.TemporaryDirectory(prefix="factory-git-local-") as temporary:
        scratch = Path(temporary)
        staging = scratch / "source.git"
        _bare(staging, base_sha)
        objects = _object_directory(staging)
        alternate = _alternate_objects(source)
        result = (
            _commit(source, accepted_sha)
            if accepted_sha is not None
            else _working_snapshot(
                source,
                _commit(source, base_sha),
                scratch,
                scope,
                excluded,
                objects={
                    "GIT_OBJECT_DIRECTORY": str(objects),
                    **alternate,
                },
            )
        )
        pack = scratch / "verified.pack"
        _pack(staging, pack, base_sha, result, env=alternate)
        clean = scratch / "verify.git"
        _bare(clean, base_sha)
        _import_pack(clean, pack)
        evidence = _verified_git(
            clean,
            base_sha,
            result,
            accepted_sha,
            _tree(clean, result),
            private_base,
            scope,
            excluded,
        )
        return _retain_verified(root, run_id, clean, evidence, pack, scope, excluded)


def verify_retained_git(
    root: Path,
    run_id: str,
    evidence: RetainedGit,
    *,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str] = frozenset(),
) -> RetainedGit:
    """Recheck direct refs and object identity without a transport or worker checkout."""
    if evidence.accepted_sha is None and scope is None:
        raise GitArchiveError("Git recovery requires verified output scope")
    _require_self_contained(root)
    _retained_ref_edits(root, run_id, evidence, create_missing=False)
    actual = _verified_git(
        root,
        evidence.base_sha,
        evidence.result_sha,
        evidence.accepted_sha,
        evidence.tree_sha,
        evidence.private_base,
        scope,
        excluded,
    )
    if actual != evidence:
        raise GitArchiveError("Retained Git base tree disagrees with its receipt")
    if evidence.private_base is None:
        require_public_base(root, evidence.base_sha)
        if evidence.accepted_sha is not None:
            require_public_base(root, evidence.accepted_sha)
    return actual


def export_retained_git(
    root: Path,
    run_id: str,
    evidence: RetainedGit,
    bundle: Path,
    *,
    scope: tuple[str, ...] | None,
    excluded: frozenset[str] = frozenset(),
) -> GitArchive:
    """Package the retained objects only for an explicitly requested export."""
    verify_retained_git(root, run_id, evidence, scope=scope, excluded=excluded)
    _bundle_result(root, evidence.base_sha, evidence.result_sha, bundle)
    return GitArchive(
        evidence.base_sha,
        evidence.result_sha,
        evidence.tree_sha,
        _digest(bundle),
        evidence.accepted_sha,
        evidence.private_base,
    )


def verify_portable_git(bundle: Path, evidence: GitArchive, *, base_only: bool) -> None:
    """Verify an exact, complete set of reachable objects in an isolated repository."""
    with tempfile.TemporaryDirectory(prefix="factory-export-git-") as temporary:
        clean = Path(temporary) / "objects.git"
        retained = _read_verified_bundle(
            clean, bundle, evidence, () if base_only else None, frozenset()
        )
        if base_only and retained.base_tree_sha != evidence.tree_sha:
            raise GitArchiveError("Before-start Git tree differs from the base")
        _assert_base_history(clean, evidence.result_sha, {})
        fsck = _git(
            clean,
            "fsck",
            "--full",
            "--no-reflogs",
            "--unreachable",
            "--no-progress",
            evidence.base_sha,
            evidence.result_sha,
        )
        if fsck.stdout.strip():
            raise GitArchiveError("Git export contains unreachable objects")


if __name__ == "__main__":
    # The host uploads this worker to a private path and invokes it inside the container.
    base, accepted, output, payload = sys.argv[1:]
    scope, excluded = _read_capture_scope(payload)
    print(
        json.dumps(
            asdict(
                _write_bundle(
                    Path.cwd(),
                    base,
                    accepted or None,
                    Path(output),
                    scope=scope,
                    excluded=excluded,
                )
            )
        )
    )
