"""Bind optional publication to the repository and branch where the fix was verified."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any, Literal
from urllib.parse import urlsplit

from factory.database.sqlite.adapter import project_store, storage_file, storage_lock
from factory.processes.improvement_patch import optional_git
from factory.processes.records import ProcessRun
from factory.runtime.retro.models import Attempt
from factory.runtime.workflow_core import Invalid, require


class RemoteUnavailable(Invalid):
    """A remote preflight failed before this run could write externally."""


def _github(remote: str | None) -> str | None:
    if not remote:
        return None
    if remote.startswith("git@github.com:"):
        path = remote.removeprefix("git@github.com:")
    else:
        try:
            parts = urlsplit(remote)
            port = parts.port
        except ValueError:
            return None
        if (
            parts.scheme not in {"https", "ssh"}
            or parts.hostname != "github.com"
            or parts.password is not None
            or (parts.scheme == "https" and (parts.username is not None or port not in {None, 443}))
            or (parts.scheme == "ssh" and (parts.username != "git" or port not in {None, 22}))
            or parts.query
            or parts.fragment
        ):
            return None
        path = parts.path.lstrip("/")
    name = path.removesuffix(".git")
    return name if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name) else None


def _origin(repo: Path) -> dict[str, str | None]:
    fetch = optional_git(repo, "remote", "get-url", "origin")
    pushes = (
        optional_git(repo, "remote", "get-url", "--push", "--all", "origin") or ""
    ).splitlines()
    push = pushes[0] if len(pushes) == 1 else None
    fetch_github, push_github = _github(fetch), _github(push)
    return {
        "github": fetch_github,
        "push_github": push_github,
        "fetch_url": fetch if fetch_github else None,
        "push_url": push if push_github else None,
    }


def pin_repository(repo: Path, target_branch: str | None, base: str | None) -> dict[str, Any]:
    repo = repo.resolve()
    discovered = optional_git(repo, "rev-parse", "--show-toplevel")
    result: dict[str, Any] = {
        "root": str(repo),
        "branch": None,
        "base": None,
        "github": None,
        "push_github": None,
        "fetch_url": None,
        "push_url": None,
        "head": None,
    }
    if not discovered:
        require(not base, "Cannot resolve a requested base outside Git")
        return result
    require(
        Path(discovered).resolve() == repo,
        "Select the repository root containing the tested installation",
    )
    result["head"] = optional_git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    result.update(_origin(repo))
    branch = target_branch or optional_git(repo, "config", "--get", "factory.targetBranch")
    if branch:
        require(
            not branch.startswith("-")
            and optional_git(repo, "check-ref-format", "--branch", branch) == branch,
            "Invalid target branch",
        )
        result["branch"] = branch
        result["base"] = optional_git(
            repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"
        ) or optional_git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    if base:
        require(re.fullmatch(r"[0-9a-f]{7,64}", base), "Use the selected base commit hash")
        expected = optional_git(repo, "rev-parse", "--verify", base + "^{commit}")
        require(
            expected and (not result["base"] or result["base"] == expected),
            "Requested base differs from target branch",
        )
        result["base"] = expected
    return result


def _hunks(patch: bytes) -> bytes:
    """Ignore only Git object IDs and line positions. Keep paths, modes, context and every changed byte."""
    lines = []
    for line in patch.splitlines(keepends=True):
        if line.startswith(b"index "):
            continue
        if line.startswith(b"@@ "):
            chunks = line.split(b" @@", 1)
            lines.append(b"@@" + chunks[-1])
        else:
            lines.append(line)
    return b"".join(lines)


def _publication_tree(repo: Path, base: str, patch: bytes) -> str:
    from tempfile import TemporaryDirectory

    from factory.processes.improvement_patch import git, trees_diff

    with TemporaryDirectory() as scratch:
        index = str(Path(scratch) / "index")
        git(repo, "read-tree", base, index=index)
        git(repo, "apply", "--cached", "--whitespace=nowarn", "-", index=index, data=patch)
        tree = git(repo, "write-tree", index=index).decode().strip()
    require(
        _hunks(trees_diff(repo, base, tree)) == _hunks(patch),
        "Full proposed PR diff differs from the verified patch",
    )
    return tree


def _gh(repo: Path, *args: str) -> str:
    import subprocess

    proc = subprocess.run(
        ["gh", *args], cwd=repo, capture_output=True, text=True, timeout=90, check=False
    )
    require(proc.returncode == 0, f"gh {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _publication_ref(run_id: str) -> str:
    return "refs/factory/self-improvement/" + run_id


def _transport[T](operation: Callable[[], T], step: str, *, started: bool) -> T:
    try:
        return operation()
    except (Invalid, OSError, TimeoutExpired) as exc:
        if started:
            raise Invalid(f"{step} failed; retry the same run to reconcile publication") from exc
        raise RemoteUnavailable(f"Local handoff: {step} unavailable before publication") from exc


def _publish(
    repo: Path,
    run_id: str,
    pin: dict[str, Any],
    patch: bytes,
    *,
    validate_files: Callable[[], None] | None = None,
) -> dict[str, str]:
    from factory.processes.improvement_patch import git

    target, branch, base = pin["github"], pin["branch"], pin["base"]
    github_repo = f"github.com/{target}"
    head = "codex/factory-" + run_id
    local_ref = _publication_ref(run_id)
    prior_commit = optional_git(repo, "rev-parse", "--verify", local_ref)

    def require_origin() -> None:
        require(
            pin["push_github"] is not None
            and pin["push_github"].casefold() == target.casefold()
            and pin["fetch_url"]
            and pin["push_url"]
            and all(pin[key] == value for key, value in _origin(repo).items()),
            "Push and fetch destinations must match the pinned repository",
        )

    def remote_ref(ref: str, *, started: bool) -> list[bytes]:
        require_origin()
        return _transport(
            lambda: git(repo, "ls-remote", "--refs", "origin", ref),
            "Git remote read",
            started=started,
        ).split()

    def check_base(*, started: bool) -> None:
        require(
            pin_repository(repo, branch, base) == pin,
            "Repository, target or base changed; recheck before delivery",
        )
        require(
            remote_ref(f"refs/heads/{branch}", started=started)[:1] == [base.encode()],
            "Remote target moved; recheck the candidate",
        )

    require_origin()
    if prior_commit is None:
        check_base(started=False)
    tree = _publication_tree(repo, base, patch)
    commit = prior_commit or (
        git(
            repo,
            "commit-tree",
            tree,
            "-p",
            base,
            "-m",
            "Apply checked factory finding " + run_id,
        )
        .decode()
        .strip()
    )
    require(
        git(repo, "show", "-s", "--format=%T %P", commit).decode().strip() == f"{tree} {base}",
        "Prepared commit no longer matches the entire verified tree",
    )

    def existing(*, started: bool) -> dict[str, str] | None:
        rows = json.loads(
            _transport(
                lambda: _gh(
                    repo,
                    "pr",
                    "list",
                    "--repo",
                    github_repo,
                    "--state",
                    "all",
                    "--head",
                    head,
                    "--json",
                    "url,headRefOid,baseRefName,state,headRepository,headRepositoryOwner",
                ),
                "GitHub PR lookup",
                started=started,
            )
        )
        require(len(rows) <= 1, "Ambiguous prior PR for this handoff")
        if not rows:
            return None
        row = rows[0]
        require(
            row["headRefOid"] == commit
            and row["baseRefName"] == branch
            and _is_pr_url(row["url"], target)
            and row["state"] in {"OPEN", "CLOSED", "MERGED"}
            and (
                row["headRepositoryOwner"]["login"] + "/" + row["headRepository"]["name"]
            ).casefold()
            == target.casefold(),
            "Existing PR does not match the pinned head and base",
        )
        return {"pr": row["url"], "commit": commit, "pr_state": row["state"]}

    previous = existing(started=prior_commit is not None)
    if previous:
        return previous
    if validate_files is not None:
        validate_files()
    head_ref = "refs/heads/" + head
    remote_head = remote_ref(head_ref, started=prior_commit is not None)
    require(
        not remote_head or remote_head[0] == commit.encode(),
        "Existing remote head belongs to different content",
    )
    check_base(started=prior_commit is not None)
    if prior_commit is None:
        # Pin the exact commit before an external write that could lose its response.
        git(repo, "update-ref", local_ref, commit, "")
    if not remote_head:
        _transport(
            lambda: git(
                repo, "push", f"--force-with-lease={head_ref}:", "origin", f"{commit}:{head_ref}"
            ),
            "Git push",
            started=True,
        )
    check_base(started=True)
    _transport(
        lambda: _gh(
            repo,
            "pr",
            "create",
            "--repo",
            github_repo,
            "--base",
            branch,
            "--head",
            head,
            "--title",
            "Apply verified factory finding",
            "--body",
            f"Checked self-improvement run {run_id}, commit {commit}.",
        ),
        "GitHub PR creation",
        started=True,
    )
    confirmed = existing(started=True)
    require(confirmed, "PR creation outcome unknown; reconcile this same head")
    assert confirmed is not None
    return confirmed


def _is_pr_url(url: str, target: str) -> bool:
    return (
        re.fullmatch(
            rf"https://github\.com/{re.escape(target)}/pull/[1-9][0-9]*", url, re.IGNORECASE
        )
        is not None
    )


def _publication_eligible(
    *,
    allow_pr: bool,
    base: str | None,
    branch: str | None,
    fetch: str | None,
    push: str | None,
) -> bool:
    same_destination = bool(fetch and fetch.casefold() == (push or "").casefold())
    return all((allow_pr, base, branch, same_destination))


def advance(root: Path, run: ProcessRun, payload: dict[str, Any]) -> dict[str, Any]:
    from factory.database.provider import current_database
    from factory.processes.improvement_patch import capture
    from factory.runtime.retro.models import AttemptUpdate
    from factory.runtime.workflow_core import digest, graph_identity

    require(
        payload in ({"action": "local"}, {"action": "publish"}),
        "Select local handoff or authorized PR",
    )
    effect = run.state.facts["effect"]
    require(effect["outcome"] == "verified", "Only a verified fix can be delivered")
    child = run.state.facts["child"]
    intake, pin = run.subject["intake"], run.subject["repository_pin"]
    repo = Path(intake["repository"])
    current = pin_repository(repo, intake["target_branch"], None)
    require(
        all(current[key] == pin[key] for key in current if key not in {"base", "head"}),
        "Repository, target or base changed; recheck before delivery",
    )
    state_root = root if project_store(root) is not None else repo
    patch_file = storage_file(state_root, effect["patch"])
    patch = patch_file.read_bytes()
    require(digest(patch) == effect["sha256"], "Verified patch changed; recheck before delivery")

    def validate_files() -> None:
        require(
            capture(repo, child["approved_files"], patch_file.parent / "blobs") == effect["after"],
            "Candidate or verified patch changed; recheck before delivery",
        )

    def validate_publication() -> None:
        validate_files()
        require(
            _delivery_attempt(root, run).status != "reopened",
            "Finding recurred on the checked edition; review the new observation before publication",
        )

    prior = optional_git(repo, "rev-parse", "--verify", _publication_ref(run.run_id))
    if prior is None:
        validate_files()
    result = {
        "outcome": "verified",
        "repository": str(repo),
        "branch": pin["branch"],
        "base": pin["base"] or pin["head"],
        "patch": str(patch_file),
        "sha256": effect["sha256"],
        "method": "local",
    }
    already_local = any(
        update.status == "delivered" and update.reference == str(patch_file)
        for update in _delivery_attempt(root, run).updates
    )
    can_publish = _publication_eligible(
        allow_pr=intake["allow_pr"],
        base=pin["base"],
        branch=pin["branch"],
        fetch=pin["github"],
        push=pin["push_github"],
    )
    if already_local:
        result["reason"] = "Verified local handoff already recorded"
    elif payload["action"] == "publish" and can_publish:
        try:
            result.update(
                _publish(repo, run.run_id, pin, patch, validate_files=validate_publication),
                method="pr",
            )
        except RemoteUnavailable as exc:
            result["reason"] = str(exc)
    else:
        require(
            prior is None,
            "Publication may have started; retry the same run to reconcile its PR",
        )
        require(
            pin_repository(repo, intake["target_branch"], intake["base"]) == pin,
            "Repository, target or base changed; recheck before delivery",
        )
        if payload["action"] == "publish":
            result["reason"] = (
                "Local handoff: missing publication permission, target branch, base or unambiguous GitHub destination"
            )
    reference = result.get("pr") or result["patch"]
    current_database().retro.update_attempt(
        root,
        run.subject["variant"],
        child["finding"],
        child["attempt"],
        AttemptUpdate(
            request_id=graph_identity(["delivery", effect["sha256"], reference]),
            status="delivered",
            evidence=effect["sha256"],
            reference=reference,
        ),
    )
    if result["method"] == "pr":
        _record_pr_state(root, run, reference, result["commit"], result["pr_state"])
    run.state.facts["delivery"] = result
    run.state.phase, run.state.terminal = "finished", "completed"
    return recorded_delivery(root, run)


def _delivery_attempt(root: Path, run: ProcessRun) -> Attempt:
    from factory.database.provider import current_database

    child = run.state.facts["child"]
    history = current_database().retro.show(root, run.subject["variant"], child["finding"])
    require(history is not None, "Delivered finding is missing")
    assert history is not None
    attempt = next((item for item in history.attempts if item.attempt_id == child["attempt"]), None)
    require(attempt is not None, "Delivered attempt is missing")
    assert attempt is not None
    return attempt


_PR_STATUS: dict[
    Literal["OPEN", "CLOSED", "MERGED"], Literal["pr-open", "closed-unmerged", "merged"]
] = {
    "OPEN": "pr-open",
    "CLOSED": "closed-unmerged",
    "MERGED": "merged",
}


def recorded_delivery(root: Path, run: ProcessRun) -> dict[str, Any]:
    """Return the original handoff with the latest observed PR outcome."""
    handoff: dict[str, Any] = run.state.facts["delivery"]
    if handoff.get("method") != "pr":
        return handoff
    attempt = _delivery_attempt(root, run)
    update = attempt.pr_update(handoff["pr"])
    if update is None:
        return handoff
    state = next(state for state, status in _PR_STATUS.items() if status == update.status)
    return {
        **handoff,
        "pr_state": state,
        "pr_outcome": update.status,
        "finding": attempt.finding_id,
        "attempt": attempt.attempt_id,
    }


def _record_pr_state(
    root: Path,
    run: ProcessRun,
    reference: str,
    commit: str,
    state: Literal["OPEN", "CLOSED", "MERGED"],
) -> None:
    from factory.database.provider import current_database
    from factory.runtime.retro.models import AttemptUpdate
    from factory.runtime.workflow_core import graph_identity

    attempt = _delivery_attempt(root, run)
    previous = attempt.pr_update(reference)
    status = _PR_STATUS[state]
    if status == (previous.status if previous else "pr-open"):
        return
    current_database().retro.update_attempt(
        root,
        run.subject["variant"],
        attempt.finding_id,
        attempt.attempt_id,
        AttemptUpdate(
            request_id=graph_identity(
                [reference, commit, status, previous.request_id if previous else None]
            ),
            status=status,
            reference=reference,
            evidence=f"{reference} at {commit}: {state}",
        ),
    )


def closed_prs(root: Path, variant: str, source: str, project: str) -> list[dict[str, str]]:
    """Show confirmed closures in the reviewed workspace without contacting GitHub."""
    from factory.database.provider import current_database

    db = current_database()
    results = []
    for attempt in db.retro.closed_pr_attempts(root, variant):
        event = attempt.last_pr_event
        if not event or not event.reference or not db.processes.exists(root, attempt.run_id):
            continue
        origin = db.processes.get(root, attempt.run_id)
        if (
            origin.subject.get("project") == project
            and origin.subject.get("intake", {}).get("source") == source
        ):
            results.append(
                {
                    "run_id": attempt.run_id,
                    "finding": attempt.finding_id,
                    "attempt": attempt.attempt_id,
                    "pr": event.reference,
                    "pr_outcome": event.status,
                }
            )
    return results


def reconcile_pr(root: Path, run: ProcessRun) -> dict[str, Any]:
    """Observe a previously delivered PR without publishing or inferring deployment."""
    from factory.runtime.workflow_core import graph_identity

    handoff = run.state.facts.get("delivery", {})
    require(handoff.get("method") == "pr", "Run has no verified PR delivery")
    pin = run.subject["repository_pin"]
    repo = Path(pin["root"])
    ref = handoff["pr"]
    require(_is_pr_url(ref, pin["github"]), "PR outside the verified repository")
    with storage_lock(
        root,
        ".factory/memory/pr-status/" + graph_identity(run.run_id) + ".lock",
        wait=True,
    ):
        view = json.loads(
            _gh(
                repo,
                "pr",
                "view",
                ref,
                "--repo",
                f"github.com/{pin['github']}",
                "--json",
                "url,state,mergedAt,headRefOid,baseRefName",
            )
        )
        require(
            view["url"] == ref
            and view["headRefOid"] == handoff["commit"]
            and view["baseRefName"] == pin["branch"],
            "PR changed beyond the checked commit or target",
        )
        state = view["state"]
        require(
            state in _PR_STATUS and (state == "MERGED") == bool(view.get("mergedAt")),
            "PR state and merge evidence disagree",
        )
        _record_pr_state(root, run, ref, handoff["commit"], state)
    return {
        "run_id": run.run_id,
        "pr": ref,
        "pr_state": state,
        "commit": handoff["commit"],
        "deployment": "Await evidence from the tested installation",
    }
