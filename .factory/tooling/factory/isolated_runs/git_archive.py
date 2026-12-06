"""Capture and verify isolated Git results without changing any checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.isolated_runs.docker import Container, DockerAdapter
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter, SandboxResource

BUNDLE_NAME = "result.bundle"
INPUT_REF = "refs/factory/input/base"
_BASE = "refs/factory/archive/base"
_RESULT = "refs/factory/archive/result"
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REMOTE_TEMP = re.compile(r"/tmp/overfactory-git\.[A-Za-z0-9]{10}")
_SANDBOX_TEMP = re.compile(r"/factory-run/overfactory-git\.[A-Za-z0-9]{10}")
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
class GitArchive:
    base_sha: str
    result_sha: str
    tree_sha: str
    bundle_sha256: str
    accepted_sha: str | None


def _git(
    root: Path,
    *arguments: str,
    extra_env: dict[str, str] | None = None,
    allow_failure: bool = False,
    allow_hooks: bool = False,
) -> subprocess.CompletedProcess[str]:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    hook_config = [] if allow_hooks else ["-c", "core.hooksPath=/dev/null"]
    try:
        result = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                *hook_config,
                "-C",
                str(root),
                *arguments,
            ],
            env={**environment, **(extra_env or {})},
            encoding="utf-8",
            errors="surrogateescape",
            capture_output=True,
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
        root, "merge-base", "--is-ancestor", base_sha, result_sha, allow_failure=True
    ).returncode:
        raise GitArchiveError("Git result does not descend from the recorded base")


def _secret_path(path: str) -> bool:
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
    ).stdout
    if any(_secret_path(path) for path in changed.split("\0") if path):
        raise GitArchiveError("Git result contains a credential path in its new commit history")


def _working_snapshot(root: Path, base_sha: str, temp: Path) -> str:
    environment = {
        "GIT_INDEX_FILE": str(temp / "snapshot.index"),
        "GIT_AUTHOR_NAME": "OverFactory",
        "GIT_AUTHOR_EMAIL": "archive@overfactory.invalid",
        "GIT_COMMITTER_NAME": "OverFactory",
        "GIT_COMMITTER_EMAIL": "archive@overfactory.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    }
    _git(root, "read-tree", base_sha, extra_env=environment)
    # The snapshot uses its own index, while the checkout's index and branches remain intact.
    exclusions = [f":(exclude,glob,icase){pattern}" for pattern in _SECRET_PATHS]
    _git(root, "add", "--all", "--", ".", *exclusions, extra_env=environment)
    tracked = _git(root, "ls-files", "--cached", "--ignored", "--exclude-standard", "-z")
    retained = [
        path
        for path in tracked.stdout.split("\0")
        if path and not _secret_path(path) and os.path.lexists(root / path)
    ]
    if retained:
        paths = temp / "tracked-paths"
        paths.write_bytes(os.fsencode("\0".join(retained) + "\0"))
        _git(
            root,
            "add",
            "--force",
            f"--pathspec-from-file={paths}",
            "--pathspec-file-nul",
            extra_env={**environment, "GIT_LITERAL_PATHSPECS": "1"},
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


def package_base(root: Path, sha: str, destination: Path) -> str:
    """Seal one exact base with all reachable objects, forbidding private history."""
    _commit(root, sha)
    tree = _tree(root, sha)
    with tempfile.TemporaryDirectory(prefix="factory-git-input-") as temporary:
        scratch = Path(temporary)
        origin = scratch / "origin.git"
        _bare(origin, sha)
        objects = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": objects.stdout.rstrip("\n")}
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


def _write_bundle(root: Path, base_sha: str, accepted_sha: str | None, bundle: Path) -> GitArchive:
    base = _commit(root, base_sha)
    with tempfile.TemporaryDirectory(prefix="factory-git-export-") as temporary:
        temp = Path(temporary)
        result = (
            _commit(root, accepted_sha) if accepted_sha else _working_snapshot(root, base, temp)
        )
        _assert_base(root, base, result)
        _assert_no_credential_files(root, base, result)
        tree = _tree(root, result)
        repository = temp / "objects.git"
        _bare(repository, base)
        object_path = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        environment = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": object_path.stdout.rstrip("\n")}
        _git(repository, "update-ref", _BASE, base, extra_env=environment)
        _git(repository, "update-ref", _RESULT, result, extra_env=environment)
        _git(
            repository,
            "bundle",
            "create",
            str(bundle),
            _BASE,
            _RESULT,
            extra_env=environment,
        )
    return GitArchive(base, result, tree, _digest(bundle), accepted_sha)


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise GitArchiveError("Git archive bundle is unavailable")
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _capture_docker(
    docker: tuple[DockerAdapter, Container],
    base_sha: str,
    accepted_sha: str | None,
    bundle: Path,
) -> GitArchive:
    adapter, resource = docker
    temporary = adapter.call(resource, ("mktemp", "-d", "/tmp/overfactory-git.XXXXXXXXXX")).strip()
    if _REMOTE_TEMP.fullmatch(temporary) is None:
        raise GitArchiveError("Docker returned an invalid temporary export path")
    worker = f"{temporary}/capture.py"
    remote_bundle = f"{temporary}/{BUNDLE_NAME}"
    try:
        adapter.upload(resource, Path(__file__).resolve(strict=True), worker)
        output = adapter.call(
            resource, ("python3.14", "-I", worker, base_sha, accepted_sha or "", remote_bundle)
        )
        try:
            evidence = GitArchive(**json.loads(output))
        except (TypeError, ValueError) as exc:
            raise GitArchiveError("Docker returned an invalid Git export receipt") from exc
        if evidence.base_sha != base_sha or evidence.accepted_sha != accepted_sha:
            raise GitArchiveError("Docker Git export differs from the recorded result")
        adapter.download(resource, remote_bundle, bundle)
        return evidence
    finally:
        adapter.call(
            resource,
            (
                "sh",
                "-c",
                'rm -f -- "$1/capture.py" "$1/result.bundle" && rmdir -- "$1"',
                "sh",
                temporary,
            ),
        )


def _capture_sandbox(
    sandbox: tuple[OpenSandboxAdapter, SandboxResource],
    base_sha: str,
    accepted_sha: str | None,
    bundle: Path,
) -> GitArchive:
    adapter, resource = sandbox
    temporary = adapter.call(
        resource, ("mktemp", "-d", "/factory-run/overfactory-git.XXXXXXXXXX")
    ).strip()
    if _SANDBOX_TEMP.fullmatch(temporary) is None:
        raise GitArchiveError("OpenSandbox returned an invalid Git export directory")
    worker = f"{temporary}/capture.py"
    remote_bundle = f"{temporary}/{BUNDLE_NAME}"
    try:
        adapter.upload(resource, Path(__file__).resolve(strict=True), worker)
        output = adapter.call(
            resource,
            (
                ".factory/.venv/bin/python",
                "-I",
                worker,
                base_sha,
                accepted_sha or "",
                remote_bundle,
            ),
            timeout=120,
        )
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
                'rm -f -- "$1/capture.py" "$1/result.bundle"; rmdir -- "$1"',
                "sh",
                temporary,
            ),
        )


def _verify_bundle(bundle: Path, evidence: GitArchive) -> None:
    if _digest(bundle) != evidence.bundle_sha256:
        raise GitArchiveError("Git archive bundle hash disagrees with its receipt")
    if evidence.accepted_sha is not None and evidence.accepted_sha != evidence.result_sha:
        raise GitArchiveError("Git archive result differs from the accepted SHA")
    with tempfile.TemporaryDirectory(prefix="factory-git-verify-") as temporary:
        clean = Path(temporary) / "verify.git"
        _bare(clean, evidence.base_sha)
        _git(clean, "bundle", "verify", str(bundle))
        advertised = _git(clean, "bundle", "unbundle", str(bundle)).stdout.splitlines()
        if set(advertised) != {f"{evidence.base_sha} {_BASE}", f"{evidence.result_sha} {_RESULT}"}:
            raise GitArchiveError("Git archive references disagree with its receipt")
        _commit(clean, evidence.base_sha)
        _commit(clean, evidence.result_sha)
        _assert_base(clean, evidence.base_sha, evidence.result_sha)
        if _tree(clean, evidence.result_sha) != evidence.tree_sha:
            raise GitArchiveError("Git archive tree disagrees with its receipt")
        _assert_no_credential_files(clean, evidence.base_sha, evidence.result_sha)


def capture_git(
    root: Path,
    run_id: str,
    base_sha: str,
    accepted_sha: str | None,
    archive: Path,
    *,
    docker: tuple[DockerAdapter, Container] | None = None,
    sandbox: tuple[OpenSandboxAdapter, SandboxResource] | None = None,
) -> GitArchive:
    """Write a self-contained Git bundle and verify it in an empty host repository."""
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
            evidence = _capture_sandbox(sandbox, base_sha, accepted_sha, bundle)
        elif docker is not None:
            evidence = _capture_docker(docker, base_sha, accepted_sha, bundle)
        else:
            evidence = _write_bundle(root, base_sha, accepted_sha, bundle)
        _verify_bundle(bundle, evidence)
        with bundle.open("rb") as stream:
            os.fsync(stream.fileno())
        try:
            os.link(bundle, destination)
        except FileExistsError:
            existing = replace(evidence, bundle_sha256=_digest(destination))
            _verify_bundle(destination, existing)
            return existing
        if os.name == "posix":
            directory_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return evidence


def verify_git_archive(archive: Path, evidence: GitArchive) -> None:
    _verify_bundle(archive.resolve(strict=True) / BUNDLE_NAME, evidence)


def restore_git_archive(root: Path, run_id: str, archive: Path, evidence: GitArchive) -> str:
    """Restore the verified accepted commit and pin it under the run's internal Git ref."""
    sha = evidence.accepted_sha
    if sha is None:
        raise GitArchiveError("Run has no accepted commit to restore")
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", run_id) is None:
        raise GitArchiveError("Invalid isolated run ID")
    ref = f"refs/factory/runs/{run_id}/accepted"
    _git(root, "check-ref-format", ref)
    bundle = archive.resolve(strict=True) / BUNDLE_NAME
    _verify_bundle(bundle, evidence)
    _git(root, "bundle", "unbundle", str(bundle))
    existing = _git(root, "rev-parse", "--verify", "-q", ref, allow_failure=True)
    if not existing.returncode and existing.stdout.strip() == sha:
        return sha
    _git(root, "update-ref", ref, sha, "0" * len(sha))
    return sha


if __name__ == "__main__":
    # The host uploads this worker to a private path and invokes it inside the container.
    base, accepted, output = sys.argv[1:]
    print(json.dumps(asdict(_write_bundle(Path.cwd(), base, accepted or None, Path(output)))))
