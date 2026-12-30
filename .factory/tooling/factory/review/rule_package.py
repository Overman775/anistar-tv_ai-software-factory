"""Pin Review policy at intake and save a complete OCR package before dispatch."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from factory.ocr import OcrError, OcrInstallation, resolve_ocr
from factory.processes.records import ProcessRun
from factory.project.profile_io import fingerprint
from factory.review import local_snapshot
from factory.review.path_policy import PathPolicy, Patterns, load_policy
from factory.review.review_policy import (
    factory_reader,
    installed_profile,
    map_locations,
    project_reader,
)
from factory.review.rule_selection import Entry, FileSide, Layer, RuleMap, load_map, resolve
from factory.runtime.contracts import ReviewGrouping
from factory.runtime.workflow_core import require


def accepted_ocr(root: Path) -> OcrInstallation:
    return resolve_ocr(root)


def _identity(binary: OcrInstallation) -> dict[str, str]:
    return {
        "platform": binary.platform,
        "version": binary.version,
        "sha256": binary.sha256,
        "schema_version": binary.schema_version,
    }


def accepted(
    root: Path,
    factory_root: Path,
    revision: str | None,
    profile: str,
    *,
    has_scope: bool,
    grouping: ReviewGrouping,
) -> dict[str, Any]:
    installed_profile(root, profile)
    factory = factory_reader(root, factory_root, revision)
    project = project_reader(root, revision)
    access = load_policy(factory, project, profile)
    factory_map, project_map = map_locations(profile)

    def project_instruction(path: str) -> bytes | None:
        if path != project_map and access.classify(path).role == "excluded":
            raise ValueError(f"Review policy excludes instruction: {path}")
        return project(path)

    errors = {}
    maps = {}
    for layer, read, path in (
        ("factory", factory, factory_map),
        ("project", project_instruction, project_map),
    ):
        try:
            loaded = load_map(read, path)
            maps[layer] = {
                "source": loaded.source,
                "version": loaded.version,
                "entries": [asdict(entry) for entry in loaded.entries],
            }
        except (OSError, ValueError) as exc:
            errors[layer] = str(exc)
    binary = None
    if has_scope:
        try:
            binary = _identity(accepted_ocr(root))
        except OcrError as exc:
            errors["ocr"] = str(exc)
    filters = {
        layer: {name: list(patterns) for name, patterns in asdict(config).items()}
        for layer, config in (("factory", access.factory), ("project", access.project))
    }
    payload = {
        "access": filters,
        "maps": maps,
        "binary": binary,
        "errors": errors,
        "grouping": grouping,
    }
    return {**payload, "id": fingerprint(payload)}


def access_of(pinned: dict[str, Any]) -> PathPolicy:
    data = pinned["access"]
    return PathPolicy(Patterns(**data["factory"]), Patterns(**data["project"]))


def pinned_policy(run: ProcessRun) -> dict[str, Any]:
    policy = run.subject.get("rules_policy")
    require(isinstance(policy, dict), "Review has no accepted rule policy. Start a new run.")
    assert isinstance(policy, dict)
    return policy


def _sides(run: ProcessRun, root: Path, manifest: dict[str, Any]) -> list[FileSide]:
    local = manifest.get("local_snapshot")
    old_revision = run.subject.get("comparison_base") or manifest.get("base_sha")
    head = manifest["head_sha"]
    sides: dict[tuple[str, Literal["old", "new"]], FileSide] = {}
    labels: tuple[Literal["old", "new"], ...] = ("old", "new")
    for row in manifest["selection"]:
        if row["role"] == "excluded":
            continue
        for side in labels:
            path = row[side]
            if not path or (path, side) in sides:
                continue
            content = None
            if path.lower().endswith(".m"):
                if (local is not None or manifest["mode"] == "feature") and side == "new":
                    blob = local_snapshot.current_blob(root, path)
                    require(blob is not None, f"Missing pinned new side: {path}")
                    assert blob is not None
                    if local:
                        require(
                            blob.identity() == local["files"][path]["new"],
                            f"New side drift: {path}",
                        )
                    elif manifest.get("source_sha256"):
                        require(
                            blob.identity()["sha256"] == manifest["source_sha256"].get(path),
                            f"Feature source drift: {path}",
                        )
                    content = blob.content
                elif local and (start := local.get("improvement_start")):
                    content = local_snapshot.saved_blob(root, start, path).content
                else:
                    revision = old_revision if side == "old" else head
                    require(isinstance(revision, str), "Missing pinned Git revision")
                    assert isinstance(revision, str)
                    content = local_snapshot.git_blob(root, revision, path).content
            sides[path, side] = FileSide(path, side, content)
    return list(sides.values())


def _map(pinned: dict[str, Any], layer: Layer) -> RuleMap:
    if layer == "ocr":
        return RuleMap("built-in", pinned["binary"]["version"])
    saved = pinned["maps"][layer]
    return RuleMap(
        saved["source"], saved["version"], tuple(Entry(**item) for item in saved["entries"])
    )


def prepare(run: ProcessRun, root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    saved = run.state.facts.get("rule_package")
    if saved is not None:
        return dict(saved)
    pinned = pinned_policy(run)
    try:
        if error := manifest.get("selection_error"):
            raise ValueError(error)
        require(
            not pinned["errors"],
            "; ".join(f"{layer}: {error}" for layer, error in pinned["errors"].items()),
        )
        if not manifest["scope_files"]:
            package: dict[str, Any] = {
                "binary": None,
                "layers": {},
                "matches": [],
                "texts": {},
                "calls": 0,
                "errors": {},
            }
        else:
            binary = accepted_ocr(root)
            require(
                _identity(binary) == pinned["binary"], "OCR release changed; capture a new Review"
            )
            package = resolve(
                binary,
                _sides(run, root, manifest),
                [
                    ("ocr", lambda: _map(pinned, "ocr")),
                    ("factory", lambda: _map(pinned, "factory")),
                    ("project", lambda: _map(pinned, "project")),
                ],
            )
    except (ValueError, OSError) as exc:
        run.state.facts["rule_error"] = str(exc)
        return {"status": "INCOMPLETE", "reason": str(exc)}
    run.state.facts.pop("rule_error", None)
    package = {
        **package,
        "status": "READY",
        "policy_id": pinned["id"],
        "snapshot_id": manifest["snapshot_id"],
    }
    run.state.facts["rule_package"] = package
    return package
