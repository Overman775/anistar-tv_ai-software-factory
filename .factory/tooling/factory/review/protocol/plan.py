"""Build and validate a fixed review plan from accepted policy, never from reported coverage."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

from pydantic import TypeAdapter, ValidationError

from factory.project.contracts import ProjectCommand, ProjectData
from factory.project.profile_io import validate_snapshot
from factory.project.profile_rules import matches, require, review_followup_commands
from factory.project.review_definition import CORE_CRITERIA, DIRECTIONS
from factory.review.command_plan import (
    active_commands,
    normalize,
    ordered_commands,
    selected_commands,
)
from factory.review.protocol.contracts import (
    SCHEMA_VERSION,
    canonical_snapshot_id,
    expected_gates,
    gates_for_profile,
    parse_manifest,
)
from factory.review.protocol.shapes import Manifest, ReviewContext
from factory.validation import validation_message

CONTEXT = TypeAdapter[ReviewContext](ReviewContext)


def review_checks(
    manifest: dict[str, Any] | Manifest, *, profile: ProjectData | None = None
) -> list[dict[str, Any]]:
    if profile is None:
        profile = validate_snapshot(manifest["project_policy"])
    return ordered_commands(active_commands(manifest, profile))


def followup_checks(
    manifest: dict[str, Any] | Manifest, *, profile: ProjectData | None = None
) -> list[ProjectCommand]:
    if profile is None:
        profile = validate_snapshot(manifest["project_policy"])
    return [
        cast(ProjectCommand, normalize(dict(check)))
        for check in review_followup_commands(profile)
        if matches(check.get("for", {}), process="code-review", scope=manifest["scope_files"])
    ]


def assignments(
    manifest: dict[str, Any] | Manifest, profile: str, *, policy: ProjectData | None = None
) -> list[dict[str, Any]]:
    coverage = (
        gates_for_profile(manifest["scope_files"], policy)
        if policy is not None
        else expected_gates(manifest["scope_files"], manifest["project_policy"])
    )
    return [
        {
            "id": lens,
            "name": name,
            "role": "reviewer",
            "profile": profile,
            "criteria": coverage[lens],
        }
        for lens, name in DIRECTIONS.items()
    ]


def validate_context(manifest: dict[str, Any] | Manifest) -> None:
    try:
        ctx = CONTEXT.validate_python(manifest.get("context"))
    except ValidationError as exc:
        raise ValueError(validation_message("Invalid review context", exc, CONTEXT)) from None
    ids = {source["id"] for source in ctx["sources"]}
    require(len(ids) == len(ctx["sources"]), "duplicate source ID")
    rids = {req["id"] for req in ctx["requirements"]}
    require(
        len(rids) == len(ctx["requirements"])
        and all(req["source_id"] in ids for req in ctx["requirements"]),
        "invalid requirement/source",
    )
    if not ctx["requirements"]:
        require(ctx["limitations"], "missing intent needs an explicit limitation")
    if manifest["mode"] == "pr":
        pr = ctx["pr"]
        require(
            pr is not None and pr["head_sha"] == manifest["head_sha"],
            "PR title/body snapshot and matching head required",
        )
    else:
        require(ctx["pr"] is None, "non-PR context must use pr=null")


def validate_plan(
    manifest: dict[str, Any] | Manifest, *, profile: ProjectData | None = None
) -> dict[str, Any] | Manifest:
    validate_context(manifest)
    if not (
        isinstance(manifest.get("command_selection_reason"), str)
        and manifest["command_selection_reason"].strip()
    ):
        raise ValueError(
            "Project policy: " + "explain command selection, including when no commands apply"
        )
    require(
        manifest.get("core_criteria") == [list(c) for c in CORE_CRITERIA],
        "core criteria changed; new intake required",
    )
    if profile is None:
        profile = validate_snapshot(manifest["project_policy"])
    _, applicability = selected_commands(manifest, profile)
    require(
        manifest.get("command_applicability", {}) == applicability,
        "project command applicability changed",
    )
    require(
        manifest.get("checks") == review_checks(manifest, profile=profile),
        "missing/changed mandatory commands",
    )
    require(
        manifest.get("followup_checks") == followup_checks(manifest, profile=profile),
        "missing/changed registered Review follow-up commands",
    )
    planned = manifest.get("assignments", [])
    reviewer = planned[0].get("profile") if planned and isinstance(planned[0], dict) else None
    require(
        isinstance(reviewer, str)
        and bool(reviewer.strip())
        and planned == assignments(manifest, reviewer, policy=profile),
        "missing/changed mandatory assignments",
    )
    sources = manifest.get("source_evidence", {})
    if not (isinstance(sources, dict)):
        raise ValueError("Project policy: " + "source_evidence must be mapping")
    from factory.review.protocol.contracts import valid_scope_path

    for path, value in sources.items():
        if not (
            valid_scope_path(path)
            and isinstance(value, dict)
            and isinstance(value.get("content"), str)
        ):
            raise ValueError("Project policy: " + "invalid source evidence")
        import hashlib

        require(
            value.get("sha256") == hashlib.sha256(value["content"].encode()).hexdigest(),
            "source evidence hash mismatch",
        )
    return manifest


def prepare(manifest: dict[str, Any], reviewer_profile: str = "reviewer") -> dict[str, Any]:
    manifest = deepcopy(manifest)
    require(
        manifest.get("schema_version", SCHEMA_VERSION) == SCHEMA_VERSION,
        "Unsupported Review schema",
    )
    manifest["schema_version"] = SCHEMA_VERSION
    manifest["core_criteria"] = [list(c) for c in CORE_CRITERIA]
    manifest.setdefault("additional_checks", [])
    manifest.setdefault("source_evidence", {})
    manifest["assignments"] = assignments(manifest, reviewer_profile)
    profile = validate_snapshot(manifest["project_policy"])
    _, manifest["command_applicability"] = selected_commands(manifest, profile)
    manifest["checks"] = review_checks(manifest, profile=profile)
    manifest["followup_checks"] = followup_checks(manifest, profile=profile)
    snapshot_id = canonical_snapshot_id(manifest)
    require(
        manifest.get("snapshot_id", snapshot_id) == snapshot_id,
        "snapshot_id differs from the pinned Review snapshot",
    )
    manifest["snapshot_id"] = snapshot_id
    from factory.review.protocol.contracts import canonical_scope_hash

    manifest["scope_hash"] = canonical_scope_hash(manifest)
    validated = parse_manifest(manifest)
    validate_plan(validated)
    return dict(validated)


def questions(manifest: dict[str, Any] | Manifest, lens: str) -> dict[str, str]:
    profile = validate_snapshot(manifest["project_policy"])
    definitions = {cid: question for cid, _, question in CORE_CRITERIA}
    definitions.update(
        {c["id"]: c["question"] for g in profile.get("gates", []) for c in g.get("criteria", [])}
    )
    return {
        cid: definitions[cid]
        for cid in expected_gates(manifest["scope_files"], manifest["project_policy"])[lens]
    }
