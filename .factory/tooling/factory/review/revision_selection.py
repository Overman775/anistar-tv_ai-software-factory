"""Select branch, PR and feature Review material from pinned candidate inputs."""

from __future__ import annotations

import base64
import subprocess
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any

from factory.project.profile_io import filter_review_snapshot, fingerprint
from factory.review import local_snapshot, selection
from factory.review.path_policy import PathPolicy, disk_reader, load_policy
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.diff import parse_diff
from factory.review.protocol.shapes import LocalFile, SelectedOperation
from factory.review.review_policy import factory_reader, git, project_reader
from factory.review.source_lines import source_lines
from factory.runtime.workflow_core import require


def _policy(
    raw: dict[str, Any], root: Path, factory_root: Path, revision: str | None
) -> tuple[PathPolicy, str]:
    profile = raw.get("project_policy")
    require(isinstance(profile, dict), "Review needs an accepted project policy")
    assert isinstance(profile, dict)
    path = (PurePosixPath(profile["profile_root"]) / profile["manifest"]).as_posix()
    factory = (
        factory_reader(root, factory_root, revision) if revision else disk_reader(factory_root)
    )
    project = project_reader(root, revision) if revision else disk_reader(root)
    return load_policy(factory, project, path), path


def _filtered_project_policy(
    raw: dict[str, Any], policy: PathPolicy, rows: list[SelectedOperation]
) -> dict[str, Any]:
    blocked = set(selection.paths(rows, role="excluded"))
    return dict(
        filter_review_snapshot(
            raw["project_policy"],
            lambda path: path not in blocked and policy.classify(path).role != "excluded",
        )
    )


def _filter_sources(
    raw: dict[str, Any], policy: PathPolicy, rows: list[SelectedOperation]
) -> dict[str, Any]:
    blocked = set(selection.paths(rows, role="excluded"))
    return {
        path: source
        for path, source in raw.get("source_evidence", {}).items()
        if valid_scope_path(path)
        and path not in blocked
        and policy.classify(path).role != "excluded"
    }


def _comparison(
    root: Path, start: str, end: str, policy: PathPolicy, requested: list[str] | None
) -> tuple[list[SelectedOperation], bytes, str | None]:
    base = git(root, "merge-base", start, end).decode().strip()
    records = iter(
        git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--find-renames",
            "--name-status",
            "-z",
            base,
            end,
            "--",
            ".",
        )
        .decode()
        .rstrip("\0")
        .split("\0")
    )
    full = []
    for status in records:
        if not status:
            continue
        path = next(records)
        require(valid_scope_path(path) and path != ".", "Invalid comparison path")
        match status[:1]:
            case "R":
                after = next(records)
                require(valid_scope_path(after) and after != ".", "Invalid comparison rename path")
                full.append(selection.operation(policy, "rename", path, after))
            case "A":
                full.append(selection.operation(policy, "add", None, path))
            case "D":
                full.append(selection.operation(policy, "delete", path, None))
            case "M" | "T":
                full.append(selection.operation(policy, "modify", path, path))
            case _:
                raise ValueError(f"Unsupported comparison operation: {status}")
    uncertain = selection.uncertain_operations(full)
    scope = set(requested) if requested is not None else None
    rows = [row for row in full if scope is None or bool(scope & {row["old"], row["new"]})]
    require(rows, "Review found no change in the requested comparison")
    error = selection.hold_uncertain(rows, uncertain)
    paths = selection.visible_paths(rows)
    patch = (
        git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--find-renames",
            "--binary",
            "--full-index",
            base,
            end,
            "--",
            *paths,
        )
        if paths
        else b""
    )
    selection.record_counts(rows, parse_diff(patch.decode("utf-8", errors="replace")))
    return rows, patch, error


def comparison(
    raw: dict[str, Any],
    root: Path,
    factory_root: Path,
) -> tuple[dict[str, Any], str]:
    base, head = raw.get("base_sha"), raw.get("head_sha")
    require(isinstance(base, str) and isinstance(head, str), "Comparison needs base and head SHAs")
    assert isinstance(base, str) and isinstance(head, str)
    active, accepted = local_snapshot.accepted_base(root, base)
    require(
        active == head and accepted == base, "Review needs full Git SHAs and the pinned checkout"
    )
    require(
        all(raw.get(field) is None for field in ("diff_file", "diff_sha256", "diff_base64")),
        "Submit pinned Git revisions and an accepted policy. Review prepares the comparison patch",
    )
    policy, _ = _policy(raw, root, factory_root, base)
    rows, patch, error = _comparison(root, base, head, policy, raw.get("scope_files"))
    result = {
        **raw,
        "scope_files": selection.visible_paths(rows),
        "selection": rows,
        "project_policy": _filtered_project_policy(raw, policy, rows),
        "diff_file": None,
        "diff_base64": base64.b64encode(patch).decode("ascii"),
        "diff_sha256": sha256(patch).hexdigest(),
        "source_evidence": _filter_sources(raw, policy, rows),
    }
    result.pop("snapshot_id", None)
    if error:
        result["selection_error"] = error
    return result, git(root, "merge-base", base, head).decode().strip()


def feature(
    raw: dict[str, Any], root: Path, factory_root: Path
) -> tuple[dict[str, Any], dict[str, LocalFile]]:
    try:
        head, _ = local_snapshot.accepted_base(root, None)
    except subprocess.CalledProcessError:
        head = None
    require(head is None or head == raw.get("head_sha"), "Feature needs the pinned checkout head")
    policy, _ = _policy(raw, root, factory_root, head)
    scope = raw.get("scope_files")
    require(isinstance(scope, list) and scope, "Feature needs an explicit, nonempty scope")
    assert isinstance(scope, list)
    require(all(valid_scope_path(path) and path != "." for path in scope), "Invalid feature scope")
    rows = [selection.operation(policy, "feature", None, path) for path in sorted(set(scope))]
    digests = {}
    identity = {}
    requested = raw.get("source_sha256", {})
    for row in rows:
        path = row["new"]
        assert path is not None
        state = local_snapshot.working_identity(root, path)
        require(state is not None, f"Feature source is missing: {path}")
        assert state is not None
        identity[path] = state
        if row["role"] == "excluded":
            continue
        content = local_snapshot.current_blob(root, path)
        require(
            content is not None and content.identity() == state, f"Feature source drift: {path}"
        )
        assert content is not None
        digest = state["sha256"]
        require(requested.get(path, digest) == digest, f"Unexpected feature source bytes: {path}")
        digests[path] = digest
        try:
            text = content.content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\0" not in text:
            row["additions"] = len(source_lines(text))
    result = {
        **raw,
        "scope_files": selection.visible_paths(rows),
        "selection": rows,
        "project_policy": _filtered_project_policy(raw, policy, rows),
        "source_sha256": digests,
        "candidate_sha256": fingerprint(identity),
        "source_evidence": _filter_sources(raw, policy, rows),
    }
    result.pop("snapshot_id", None)
    return result, identity
