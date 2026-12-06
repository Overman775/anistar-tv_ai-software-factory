"""Explicit branch and GitHub pull request delivery of archived commits."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from factory.git_environment import checkout_environment
from factory.isolated_runs.contracts import PullRequestRecipient
from factory.isolated_runs.git_archive import _commit, _git


class DeliveryError(ValueError):
    """Explicit result delivery could not be completed or reconciled."""


@dataclass(frozen=True)
class RemoteDestination:
    recipient: PullRequestRecipient
    url: str = field(repr=False)


class _PullRequest(BaseModel):
    model_config = ConfigDict(strict=True)

    url: str
    headRefOid: str
    headRefName: str
    baseRefName: str
    isCrossRepository: bool


_PULL_REQUESTS = TypeAdapter(list[_PullRequest])
_PR_FIELDS = "url,headRefOid,headRefName,baseRefName,isCrossRepository"
_GITHUB_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


def _branch_ref(root: Path, branch: str) -> str:
    if branch.startswith(("-", "refs/")) or branch == "HEAD":
        raise DeliveryError("Expected a short Git branch name")
    ref = f"refs/heads/{branch}"
    _git(root, "check-ref-format", ref)
    return ref


def deliver_branch(root: Path, commit_sha: str, branch: str) -> str:
    """Create the requested local branch by compare-and-set without checking it out."""
    sha = _commit(root, commit_sha)
    ref = _branch_ref(root, branch)
    existing = _git(root, "rev-parse", "--verify", "-q", ref, allow_failure=True)
    if not existing.returncode:
        if existing.stdout.strip() != sha:
            raise DeliveryError(f"Local branch {branch} points at a different commit")
        return branch
    created = _git(
        root, "update-ref", ref, sha, "0" * len(sha), allow_failure=True, allow_hooks=True
    )
    if created.returncode:
        concurrent = _git(root, "rev-parse", "--verify", "-q", ref, allow_failure=True)
        if concurrent.returncode or concurrent.stdout.strip() != sha:
            raise DeliveryError(f"Could not create local branch {branch}")
    return branch


def _github_repository(url: str) -> str:
    if any(character.isspace() or ord(character) < 32 for character in url):
        raise DeliveryError("Expected a GitHub HTTPS or SSH remote URL")
    prefixed = re.fullmatch(r"git@([a-zA-Z0-9.:-]+):([^/]+/[^/]+)", url)
    if prefixed is not None:
        host, project = prefixed.groups()
    else:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.scheme not in ("https", "ssh"):
            raise DeliveryError("Expected a GitHub HTTPS or SSH remote URL")
        if (
            parsed.query
            or parsed.fragment
            or parsed.password is not None
            or parsed.username not in (None, "git")
            or parsed.scheme == "https"
            and parsed.username is not None
        ):
            raise DeliveryError("GitHub remote URL contains unsupported extra components")
        host = parsed.netloc.rsplit("@", maxsplit=1)[-1]
        project = parsed.path.removeprefix("/")
    pieces = project.removesuffix(".git").split("/")
    if len(pieces) != 2 or any(_GITHUB_NAME.fullmatch(piece) is None for piece in pieces):
        raise DeliveryError("GitHub remote must identify one owner and repository")
    return f"{host}/{'/'.join(pieces)}".casefold()


def remote_destination(root: Path, remote: str) -> RemoteDestination:
    if _GITHUB_NAME.fullmatch(remote) is None:
        raise DeliveryError("Invalid named GitHub remote")
    fetch_result = _git(root, "remote", "get-url", "--all", "--", remote, allow_failure=True)
    push_result = _git(
        root, "remote", "get-url", "--push", "--all", "--", remote, allow_failure=True
    )
    fetched, pushed = fetch_result.stdout.splitlines(), push_result.stdout.splitlines()
    if fetch_result.returncode or push_result.returncode or len(fetched) != 1 or len(pushed) != 1:
        raise DeliveryError("Expected one fetch and one push URL for GitHub delivery")
    try:
        repository = _github_repository(fetched[0])
        push_repository = _github_repository(pushed[0])
    except ValueError:
        raise DeliveryError("Expected a GitHub remote without embedded credentials") from None
    if push_repository != repository:
        raise DeliveryError("GitHub fetch and push URLs identify different repositories")
    return RemoteDestination(PullRequestRecipient(remote=remote, repository=repository), pushed[0])


def _gh(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["gh", "pr", *arguments],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            check=False,
            env=checkout_environment(),
        )
    except OSError as exc:
        raise DeliveryError(f"GitHub CLI unavailable: {exc.strerror}") from exc


def _existing_pr(root: Path, repository: str, head: str, base: str, sha: str) -> str | None:
    result = _gh(
        root,
        "list",
        "--repo",
        repository,
        "--state",
        "all",
        "--head",
        head,
        "--base",
        base,
        "--json",
        _PR_FIELDS,
        "--limit",
        "100",
    )
    if result.returncode:
        raise DeliveryError(f"Could not reconcile GitHub pull requests: {result.stderr.strip()}")
    try:
        requests = _PULL_REQUESTS.validate_json(result.stdout)
    except ValidationError as exc:
        raise DeliveryError("GitHub returned invalid pull request data") from exc
    matches = [
        request
        for request in requests
        if not request.isCrossRepository
        and request.headRefName == head
        and request.baseRefName == base
    ]
    if not matches:
        return None
    if len(matches) != 1 or matches[0].headRefOid != sha:
        raise DeliveryError(
            "Existing GitHub pull request has ambiguous identity or a different head"
        )
    return matches[0].url


def _remote_sha(repo: Path, url: str, config: dict[str, str], ref: str) -> str | None:
    result = _git(repo, "ls-remote", "--refs", "--", url, ref, extra_env=config, allow_failure=True)
    if result.returncode:
        raise DeliveryError("Cannot read the verified GitHub repository")
    if not result.stdout.strip():
        return None
    sha, separator, found = result.stdout.strip().partition("\t")
    if not separator or found != ref or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha) is None:
        raise DeliveryError("Git remote returned an unexpected branch")
    return sha


def _publish_head(repo: Path, url: str, config: dict[str, str], head_ref: str, sha: str) -> None:
    current = _remote_sha(repo, url, config, head_ref)
    if current is None:
        attempted = _git(
            repo,
            "push",
            f"--force-with-lease={head_ref}:",
            "--",
            url,
            f"{sha}:{head_ref}",
            extra_env=config,
            allow_failure=True,
            allow_hooks=True,
        )
        if attempted.returncode:
            current = _remote_sha(repo, url, config, head_ref)
            if current != sha:
                raise DeliveryError("Git or its pre-push hook rejected the verified GitHub push")
        return
    if current != sha:
        raise DeliveryError("GitHub delivery branch already points at a different commit")


def _git_credentials(root: Path) -> dict[str, str]:
    """Carry standard Git authentication into a repo without URL rewrite settings."""
    configured = _git(root, "config", "--null", "--list").stdout.split("\0")
    retained: list[tuple[str, str]] = []
    for entry in configured:
        key, separator, value = entry.partition("\n")
        if separator and (key.startswith("credential.") or key == "core.sshcommand"):
            retained.append((key, value))
    # A direct URL is used inside a blank Git config even when origin changes mid-delivery.
    hooks = _git(
        root, "rev-parse", "--path-format=absolute", "--git-path", "hooks", allow_hooks=True
    ).stdout.strip()
    retained.extend((("http.followRedirects", "false"), ("core.hooksPath", hooks)))
    config = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": str(len(retained)),
    }
    for index, (key, value) in enumerate(retained):
        config[f"GIT_CONFIG_KEY_{index}"] = key
        config[f"GIT_CONFIG_VALUE_{index}"] = value
    return config


def _push_accepted(root: Path, url: str, base_ref: str, head_ref: str, sha: str) -> None:
    config = _git_credentials(root)
    objects = _git(
        root, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    ).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="factory-pr-") as directory:
        repo = Path(directory)
        object_format = "sha1" if len(sha) == 40 else "sha256"
        _git(
            repo,
            "init",
            "--bare",
            "--template=",
            f"--object-format={object_format}",
            extra_env=config,
        )
        config["GIT_OBJECT_DIRECTORY"] = objects
        if _remote_sha(repo, url, config, base_ref) is None:
            raise DeliveryError("GitHub base branch is unavailable")
        _publish_head(repo, url, config, head_ref, sha)


def deliver_pr(
    root: Path, run_id: str, commit_sha: str, base: str, destination: RemoteDestination
) -> str:
    """Publish an immutable run head and reconcile one PR for it and the explicit base."""
    sha = _commit(root, commit_sha)
    base_ref = _branch_ref(root, base)
    head = f"factory/isolated/{run_id}"
    head_ref = _branch_ref(root, head)
    repository = destination.recipient.repository
    existing = _existing_pr(root, repository, head, base, sha)
    if existing is not None:
        return existing
    _push_accepted(root, destination.url, base_ref, head_ref, sha)
    title = _git(root, "show", "-s", "--format=%s", sha).stdout.strip() or f"Factory run {run_id}"
    result = _gh(
        root,
        "create",
        "--repo",
        repository,
        "--head",
        head,
        "--base",
        base,
        "--title",
        title,
        "--body",
        f"OverFactory run `{run_id}` accepted commit `{sha}`.",
    )
    existing = _existing_pr(root, repository, head, base, sha)
    if existing is not None:
        return existing
    detail = (
        result.stderr.strip()
        if result.returncode
        else "GitHub did not return the created pull request"
    )
    raise DeliveryError(detail)
