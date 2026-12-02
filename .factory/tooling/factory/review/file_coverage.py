"""Account for each candidate change using exact evidence in the finalized Review."""

from collections import defaultdict
from typing import Any

from factory.review.protocol.diff import SourceReader, load_diff_context
from factory.review.protocol.evidence import validate_evidence


def summarize(
    manifest: dict[str, Any],
    directions: dict[str, list[dict[str, Any]]],
    findings: list[dict[str, Any]],
    *,
    read_source: SourceReader | None = None,
) -> dict[str, Any]:
    diff, issues = load_diff_context(manifest, read_source=read_source)
    cited: dict[str, set[str]] = defaultdict(set)
    groups = (direction[-1].get("gates") for direction in directions.values() if direction)
    gates = [
        gate
        for group in groups
        if isinstance(group, list)
        for gate in group
        if isinstance(gate, dict) and gate.get("status") in {"PASS", "FINDING"}
    ]
    if not issues:
        for item in [*gates, *findings]:
            entries = item.get("evidence")
            if not isinstance(entries, list):
                continue
            for evidence in entries:
                valid, _ = validate_evidence(evidence, manifest, diff, {})
                if valid and "path" in evidence:
                    cited[evidence["path"]].add(
                        str(evidence.get("side") or evidence.get("operation") or evidence["kind"])
                    )
    result = {}
    line_sides = {side: {path for path, _line in diff.get(side, [])} for side in ("old", "new")}
    for path in manifest["scope_files"]:
        required = operations(diff, line_sides, path)
        observed = cited[path]
        entries = [
            {
                "operation": operation,
                "status": "cited" if bool(eligible & observed) else "skipped",
                "reason": (
                    "Accepted Review evidence cites this change"
                    if eligible & observed
                    else "The Review reading has no accepted path evidence for this change"
                ),
            }
            for operation, eligible in required
        ]
        result[path] = entries
    return result


def operations(
    diff: dict[str, Any], lines: dict[str, set[str]], path: str
) -> list[tuple[str, set[str]]]:
    sections = diff.get("sections", {}).get(path, [])
    required = [
        (label, keys)
        for section, label, keys in (
            ("remove", "remove_file", {"old", "binary"}),
            ("create", "create_file", {"new", "binary"}),
        )
        if section in sections
    ]
    required.extend(
        (label, {side})
        for side, label, operation in (
            ("old", "delete_lines", "remove"),
            ("new", "add_lines", "create"),
        )
        if path in lines[side] and operation not in sections
    )
    if path in diff.get("binary", set()) and not any(op in sections for op in ("remove", "create")):
        required.append(("binary", {"binary"}))
    required.extend(
        (item["operation"], {item["operation"]})
        for item in diff.get("file_operations", {}).get(path, [])
    )
    return required or [("inspect", {"inspection", "old", "new", "binary"})]
