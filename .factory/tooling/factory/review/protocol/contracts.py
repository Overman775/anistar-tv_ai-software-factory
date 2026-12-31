"""Review identities, scope constraints and project gate registry."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import ntpath
import os
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pydantic.json_schema import GenerateJsonSchema

from factory.project.contracts import ProjectData
from factory.project.contracts import Snapshot as Snapshot
from factory.project.profile_io import validate_snapshot as validate_snapshot
from factory.project.profile_rules import matches as matches
from factory.project.profile_rules import require as require
from factory.project.profile_rules import review_criteria as review_criteria
from factory.project.review_definition import CORE_CRITERIA as CORE_CRITERIA
from factory.project.review_definition import DIRECTIONS as DIRECTIONS
from factory.review.protocol.shapes import Manifest, SelectedOperation
from factory.runtime.workflow_core import graph_identity
from factory.validation import validation_message

MANIFEST = TypeAdapter[Manifest](Manifest)
SCHEMA_VERSION = "5"


class PacketSchema(GenerateJsonSchema):
    """Keep explicit annotations without echoing each field name as a title."""

    def field_title_should_be_set(self, schema: object) -> bool:
        return False


LENSES = ("system-design", "runtime-safety", "verification-quality")


GATE_STATUSES = {"PASS", "FINDING", "NOT_APPLICABLE", "NOT_RUN"}


TOOL_STATUSES = {"PASS", "FAIL", "BLOCKED", "NOT_APPLICABLE", "NOT_RUN"}


SEVERITIES = {"critical", "high", "medium"}


CONFIDENCES = {"high", "medium", "low"}


VERDICTS = {"APPROVE", "NEEDS_WORK", "RETHINK"}


IDENTITY_FIELDS = (
    "schema_version",
    "review_id",
    "mode",
    "base_sha",
    "head_sha",
    "scope_hash",
    "snapshot_id",
)


# Project data is supplied by the pinned review manifest, never module globals.

UNIVERSAL_GATES = {lens: tuple(c[0] for c in CORE_CRITERIA if c[1] == lens) for lens in DIRECTIONS}


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canonical_snapshot_id(manifest: dict[str, Any] | Manifest) -> str:
    if local := manifest.get("local_snapshot"):
        return str(local["id"])
    if manifest.get("selection"):
        return graph_identity(
            {
                "mode": manifest["mode"],
                "candidate_checkout": manifest.get("candidate_checkout"),
                "base_sha": manifest.get("base_sha"),
                "head_sha": manifest["head_sha"],
                "paths": sorted(
                    {
                        path
                        for row in manifest["selection"]
                        for path in (row["old"], row["new"])
                        if path is not None
                    }
                ),
                "candidate_sha256": manifest.get("candidate_sha256"),
            }
        )
    return graph_identity(
        {
            field: manifest.get(field)
            for field in (
                "mode",
                "candidate_checkout",
                "base_sha",
                "head_sha",
                "scope_files",
                "diff_sha256",
                "source_sha256",
            )
        }
    )


def canonical_scope_hash(manifest: dict[str, Any] | Manifest) -> str:
    payload = {
        "mode": manifest.get("mode"),
        "target": manifest.get("target"),
        "base_sha": manifest.get("base_sha"),
        "head_sha": manifest.get("head_sha"),
        "scope_files": manifest.get("scope_files"),
        "diff_sha256": manifest.get("diff_sha256"),
        "core_criteria": manifest.get("core_criteria"),
        "context": manifest.get("context"),
        "assignments": manifest.get("assignments"),
        "checks": manifest.get("checks"),
        "followup_checks": manifest.get("followup_checks"),
        "additional_checks": manifest.get("additional_checks"),
        "command_selection_reason": manifest.get("command_selection_reason"),
        "source_evidence": manifest.get("source_evidence"),
        "project_policy_sha256": manifest.get("project_policy", {}).get("sha256"),
        "snapshot_id": manifest.get("snapshot_id"),
        "policy_decisions": manifest.get("policy_decisions"),
        "command_applicability": manifest.get("command_applicability"),
    }
    if rows := manifest.get("selection"):
        payload["selection"] = rows
        payload["selection_error"] = manifest.get("selection_error")
    if manifest.get("mode") == "feature":
        payload["source_sha256"] = manifest.get("source_sha256")
    if "policy_base_sha" in manifest:
        payload["policy_base_sha"] = manifest["policy_base_sha"]
    if "implement_verified_checks" in manifest:
        payload["implement_verified_checks"] = manifest["implement_verified_checks"]
    if local := manifest.get("local_snapshot"):
        payload["observed"] = local["observed"]
        payload["entire_checkout"] = local["entire_checkout"]
    return sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def valid_scope_path(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or "\\" in value
        or ntpath.splitdrive(value)[0]
        or (os.name == "nt" and ntpath.isreserved(value))
    ):
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and ".." not in path.parts
        and all(part.casefold() != ".git" for part in path.parts)
        and str(path) == value
    )


def feature_bytes(manifest: dict[str, Any] | Manifest, path: str) -> bytes:
    from factory.review.local_snapshot import current_blob

    expected = (manifest.get("source_sha256") or {}).get(path)
    if not valid_scope_path(path) or path not in manifest.get("scope_files", ()) or not expected:
        raise ValueError(f"feature source outside the pinned scope: {path}")
    blob = current_blob(Path.cwd(), path)
    if blob is None:
        raise ValueError(f"feature source missing for {path}")
    if blob.identity()["sha256"] != expected:
        raise ValueError(f"feature source bytes changed for {path}")
    return blob.content


def feature_source_errors(manifest: dict[str, Any] | Manifest) -> list[str]:
    scope = manifest.get("scope_files")
    hashes = manifest.get("source_sha256")
    if not isinstance(scope, list) or not isinstance(hashes, dict):
        return ["manifest: feature requires source_sha256 map"]
    if set(hashes) != set(scope):
        return ["manifest: feature source_sha256 keys must exactly equal scope_files"]
    errors: list[str] = []
    for path in scope:
        digest = hashes.get(path)
        if not re.fullmatch(r"[0-9a-f]{64}", str(digest or "")):
            errors.append(f"manifest: feature source_sha256 invalid for {path}")
            continue
        try:
            feature_bytes(manifest, path)
        except (OSError, ValueError) as exc:
            errors.append(f"manifest: {exc}")
    return errors


def parse_manifest(raw: object) -> Manifest:
    try:
        return MANIFEST.validate_python(raw)
    except ValidationError as exc:
        raise ValueError(validation_message("Invalid review manifest", exc, MANIFEST)) from None


def validate_manifest(raw: object) -> list[str]:
    try:
        manifest = parse_manifest(raw)
    except ValueError as exc:
        return [str(exc)]
    errors: list[str] = []
    profile: ProjectData | None = None
    try:
        from factory.review.protocol.plan import validate_plan

        profile = validate_snapshot(manifest.get("project_policy"))
        validate_plan(manifest, profile=profile)
    except (ValueError, TypeError, KeyError) as exc:
        errors.append(f"review plan: {exc}")
    try:
        if profile is None:
            profile = validate_snapshot(manifest.get("project_policy"))
        gates_for_profile(manifest.get("scope_files", []), profile)
        policy_base = manifest.get("policy_base_sha", manifest["base_sha"])
        if "policy_base_sha" in manifest and manifest["mode"] != "local":
            errors.append("manifest: a separate policy base requires Local Review")
        if manifest["mode"] in {"branch", "pr", "local"} and manifest["project_policy"][
            "source"
        ] != "git:" + str(policy_base):
            errors.append("manifest: project policy must come from the pinned base SHA")
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
    scope = manifest["scope_files"]
    if (
        (not scope and not manifest.get("selection"))
        or any(not valid_scope_path(path) for path in scope)
        or scope != sorted(set(scope))
    ):
        errors.append("manifest: scope_files must be nonempty, sorted, unique relative paths")
    mode = manifest.get("mode")
    if mode in {"branch", "pr"}:
        if manifest["base_sha"] is None:
            errors.append(f"manifest: {mode} requires full base_sha")
        if manifest.get("diff_file") is None and "diff_base64" not in manifest:
            errors.append(f"manifest: {mode} requires diff_file")
        if manifest.get("diff_sha256") is None:
            errors.append(f"manifest: {mode} requires diff_sha256")
    elif mode == "feature":
        if manifest.get("base_sha") is not None:
            errors.append("manifest: feature requires null base_sha")
        if manifest.get("diff_file") is not None or manifest.get("diff_sha256") is not None:
            errors.append("manifest: feature forbids diff_file and diff_sha256")
        errors.extend(feature_source_errors(manifest))
    elif mode == "local":
        errors.extend(local_snapshot_errors(manifest))
    if mode != "local" and "local_snapshot" in manifest:
        errors.append("manifest: local snapshot fields require local mode")
    if manifest["snapshot_id"] != canonical_snapshot_id(manifest):
        errors.append("manifest: snapshot_id mismatch")
    if mode in {"branch", "pr", "local"} and manifest.get("source_sha256") not in (None, {}):
        errors.append("manifest: branch/PR/local source_sha256 must be absent or null")
    if manifest.get("scope_hash") != canonical_scope_hash(manifest):
        errors.append("manifest: scope_hash mismatch")
    return errors


def local_snapshot_errors(manifest: Manifest) -> list[str]:
    local = manifest.get("local_snapshot")
    if local is None:
        return ["manifest: local review requires a captured snapshot"]
    expected: dict[str, object] = {
        key: local[key] for key in ("workspace", "base_sha", "head_sha", "files", "diff_sha256")
    }
    if start := local.get("improvement_start"):
        expected["improvement_start"] = start
        expected["selection"] = local.get("selection")
        if (
            local["entire_checkout"]
            or "selection" not in local
            or local["head_sha"] != local["base_sha"]
            or start["files"].keys() != local["observed"].keys()
            or any(
                (local["files"][p]["old"] if p in local["files"] else local["observed"][p]) != old
                for p, old in start["files"].items()
            )
        ):
            return ["manifest: self-improvement start differs from the captured files"]
    rows: list[SelectedOperation] | None = local.get("selection")
    expected_scope = sorted(local["files"])
    if rows is not None:
        from factory.review.selection import paths, visible_paths

        if (
            not rows
            or paths(rows) != expected_scope
            or rows != manifest.get("selection")
            or local.get("selection_error") != manifest.get("selection_error")
        ):
            return ["manifest: local snapshot selection mismatch"]
        expected_scope = visible_paths(rows)
        del expected["diff_sha256"]
    if (
        manifest.get("snapshot_id") != local["id"]
        or local["id"] != graph_identity(expected)
        or manifest["base_sha"] != local["base_sha"]
        or manifest["head_sha"] != local["head_sha"]
        or manifest.get("diff_sha256") != local["diff_sha256"]
        or manifest.get("diff_file") is not None
        or manifest["scope_files"] != expected_scope
        or any(sides["old"] == sides["new"] for sides in local["files"].values())
    ):
        return ["manifest: local snapshot identity mismatch"]
    if any(not valid_scope_path(path) for path in local["observed"]) or any(
        path not in local["observed"] or local["observed"][path] != sides["new"]
        for path, sides in local["files"].items()
    ):
        return ["manifest: local snapshot observations differ from captured change"]
    try:
        raw = base64.b64decode(local["diff_base64"], validate=True)
    except ValueError, binascii.Error:
        return ["manifest: local diff is not valid Base64"]
    if hashlib.sha256(raw).hexdigest() != local["diff_sha256"]:
        return ["manifest: local diff sha256 mismatch"]
    return []


def wire_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {field: manifest[field] for field in IDENTITY_FIELDS}


def identity_errors(
    value: Mapping[str, object], manifest: Mapping[str, object], label: str
) -> list[str]:
    return [
        f"{label}: identity mismatch for {field}"
        for field in IDENTITY_FIELDS
        if value.get(field) != manifest.get(field)
    ]


def expected_gates(scope_files: list[str], policy: Any) -> dict[str, list[str]]:
    return gates_for_profile(scope_files, validate_snapshot(policy))


def gates_for_profile(scope_files: list[str], profile: ProjectData) -> dict[str, list[str]]:
    result = {lens: list(gates) for lens, gates in UNIVERSAL_GATES.items()}
    core = {g for gates in UNIVERSAL_GATES.values() for g in gates}
    for gate in review_criteria(profile, "code-review.complete"):
        require(gate["id"] not in core, "project gate cannot replace universal gate")
        if matches(gate.get("for", {}), process="code-review", scope=scope_files):
            result[gate["lens"]].append(gate["id"])
    return {lens: sorted(gates) for lens, gates in result.items()}
