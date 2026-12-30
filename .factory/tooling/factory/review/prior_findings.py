"""Evidence for unresolved findings carried within the current Review contract."""

from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.processes.records import ProcessRepository
from factory.review import rule_package, selection
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.diff import SourceReader, load_diff_context, parse_diff
from factory.review.protocol.evidence import validate_evidence, validate_tool_results
from factory.review.protocol.shapes import FindingResolution, ReviewReportRef
from factory.review.recheck_diff import candidate_delta, permitted_snapshot
from factory.review.report_versions import read_report
from factory.runtime.workflow_core import require

RESOLUTIONS = TypeAdapter[list[FindingResolution]](list[FindingResolution])


def prior_reading(
    repository: ProcessRepository,
    root: Path,
    reference: ReviewReportRef,
    report: dict[str, Any],
    captured: dict[str, Any],
) -> dict[str, Any]:
    manifest = captured["manifest"]
    previous = repository.get(root, reference["review_id"])
    previous_context = previous.subject["manifest"]["context"]
    require(
        previous.subject["workspace"] == str(root.resolve())
        and previous.subject["manifest"]["target"] == manifest["target"]
        and previous_context["requirements"] == manifest["context"]["requirements"],
        "Previous Review must concern the same task and workspace",
    )
    prior = dict(report.get("open_prior_findings", {}))
    required = set(report.get("blocking_finding_ids", []))
    prior.update(
        (item["finding_id"], item)
        for item in report.get("findings", [])
        if item["finding_id"] in required
    )
    old_policy = rule_package.pinned_policy(previous)
    new_policy = captured["rules_policy"]
    blocked = set(selection.paths(manifest["selection"], role="excluded"))
    access = rule_package.access_of(new_policy)

    def permits(path: str) -> bool:
        return (
            valid_scope_path(path)
            and path not in blocked
            and access.classify(path).role != "excluded"
        )

    old_scope = previous.subject["manifest"]["scope_files"]
    may_refer = old_policy["id"] == new_policy["id"] and all(
        permits(path) for path in set(old_scope) | publication_paths(report)
    )
    tracked = {item["finding_id"]: item for item in report.get("findings", [])}
    tracked.update(prior)
    accepted = {
        key: item
        if may_refer or (paths := finding_paths(item)) and all(permits(path) for path in paths)
        else {
            "finding_id": key,
            "withheld": True,
            "reason": "Current Review policy restricts prior evidence",
        }
        for key, item in tracked.items()
    }
    prior = {key: accepted[key] for key in prior}
    last_read = (
        (reference if report["pipeline_status"] == "COMPLETE" else report.get("last_read"))
        if may_refer
        else None
    )
    delta = None
    current = manifest.get("local_snapshot")
    earlier = repository.get(root, last_read["review_id"]) if last_read else None
    if last_read and earlier:
        earlier_report = read_report(repository, root, last_read)
        previous_paths = set(earlier.subject["manifest"]["scope_files"]) | publication_paths(
            earlier_report
        )
        if not all(permits(path) for path in previous_paths):
            last_read = None
    if last_read and current and earlier:
        if pinned := earlier.subject["manifest"].get("local_snapshot"):
            if rule_package.pinned_policy(earlier)["id"] == new_policy["id"]:
                left = permitted_snapshot(pinned, permits)
                right = permitted_snapshot(current, permits)
                if left is not None and right is not None:
                    delta = candidate_delta(root, left, right)
                    if delta is not None:
                        delta["from_snapshot"] = pinned["id"]
                        delta["to_snapshot"] = current["id"]
    return {
        "last_read": last_read,
        "open_prior_findings": prior,
        "tracked_prior_findings": {
            key: {"withheld": item.get("withheld", False)} for key, item in accepted.items()
        },
        "recheck_diff": delta,
        "prior_reference_visible": may_refer,
    }


def finding_paths(finding: dict[str, Any]) -> set[str]:
    paths = {
        path
        for item in [finding, *finding.get("evidence", [])]
        for key in ("path", "old_path", "new_path")
        if isinstance(path := item.get(key), str) and path
    }
    if reference := finding.get("rule_reference"):
        paths.add(reference["path"])
        if reference["layer"] in {"worker", "project"}:
            paths.add(reference["source"])
        elif reference["layer"] == "factory":
            paths.add(".factory/" + reference["source"])
    return paths


def publication_paths(report: dict[str, Any]) -> set[str]:
    items = [
        *report.get("findings", []),
        *report.get("open_prior_findings", {}).values(),
        *report.get("behavior_effects", []),
        *report.get("rule_warnings", []),
    ]
    for dismissal in report.get("dismissed_findings", []):
        items.extend((dismissal, dismissal["finding"]))
    return {path for item in items for path in finding_paths(item)}


def restrict_mutations(captured: dict[str, Any], rechecks: dict[str, Any]) -> dict[str, Any]:
    access = rule_package.access_of(captured["rules_policy"])
    blocked = set(selection.paths(captured["manifest"]["selection"], role="excluded"))
    result = {}
    for key, item in rechecks.items():
        if item.get("withheld"):
            result[key] = item
            continue
        scenario, patch = item["scenario"], item.get("patch")
        paths = set(scenario.get("paths", []))
        valid = bool(paths)
        if patch:
            try:
                diff = parse_diff(patch["diff"])
                paths.update(diff["paths"])
                paths.update(
                    entry["old_path"]
                    for entries in diff["file_operations"].values()
                    for entry in entries
                    if entry["operation"] == "rename"
                )
                paths.update(patch["paths"])
            except KeyError, TypeError, ValueError:
                valid = False
        result[key] = (
            item
            if valid
            and all(
                path not in blocked and access.classify(path).role != "excluded" for path in paths
            )
            else {"withheld": True, "finding_id": scenario["finding_id"]}
        )
    return result


def blocked_metadata(previous: dict[str, Any]) -> dict[str, Any]:
    return {
        "previous_review": previous["reference"]
        if previous.get("prior_reference_visible")
        else None,
        "last_read": previous["last_read"],
        "open_prior_findings": previous["open_prior_findings"],
        "required_mutation_rechecks": previous["mutation_rechecks"],
    }


def resolved_findings(
    manifest: dict[str, Any],
    checks: dict[str, Any],
    previous: dict[str, Any],
    raw: object,
    *,
    read_source: SourceReader | None = None,
) -> tuple[dict[str, Any], list[FindingResolution]]:
    resolutions = RESOLUTIONS.validate_python(raw)
    pending = dict(previous["open_prior_findings"])
    tracked = previous.get("tracked_prior_findings", pending)
    ids = [row["finding_id"] for row in resolutions]
    require(len(set(ids)) == len(ids), "Prior finding has multiple dispositions")
    if not resolutions:
        return pending, resolutions
    diff, source_errors = load_diff_context(manifest, read_source=read_source)
    _, command_counts, receipt_errors, _ = validate_tool_results(list(checks.values()), manifest)
    require(not source_errors and not receipt_errors, "Prior finding evidence is unavailable")
    for row in resolutions:
        finding = row["finding_id"]
        require(finding in tracked, "Disposition must name an outstanding prior finding")
        for item in row["evidence"]:
            accepted, error = validate_evidence(item, manifest, diff, command_counts)
            require(accepted, error or "Invalid evidence for prior finding")
        if row["status"] == "resolved":
            require(
                not tracked[finding].get("withheld"),
                "Current policy withholds the prior finding basis",
            )
            require(
                any(
                    item["kind"] in {"inspection", "tool", "file_operation", "binary"}
                    or item["kind"] == "source"
                    and item["side"] == "new"
                    for item in row["evidence"]
                ),
                "Prior finding resolution needs current-candidate evidence",
            )
            pending.pop(finding, None)
    return pending, resolutions


def comparison(
    report: dict[str, Any],
    previous: dict[str, Any],
    open_findings: dict[str, Any],
    decisions: list[FindingResolution],
) -> dict[str, list[str]]:
    before = set(previous.get("tracked_prior_findings", previous["open_prior_findings"]))
    findings = {row["finding_id"] for row in report.get("findings", [])}
    closed = {row["finding_id"] for row in decisions if row["status"] == "resolved"}
    return {
        "new": sorted(findings - before),
        "confirmed": sorted((findings & before) - closed),
        "closed": sorted(closed),
        "unverified": sorted((before | set(open_findings)) - findings - closed),
    }
