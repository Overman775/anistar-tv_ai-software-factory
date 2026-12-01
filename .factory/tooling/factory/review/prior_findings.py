"""Evidence for unresolved findings carried within the current Review contract."""

from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.processes.records import ProcessRepository
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.evidence import validate_evidence, validate_tool_results
from factory.review.protocol.shapes import FindingResolution, ReviewReportRef
from factory.review.recheck_diff import candidate_delta
from factory.review.report_versions import read_report
from factory.runtime.workflow_core import require

RESOLUTIONS = TypeAdapter[list[FindingResolution]](list[FindingResolution])


def prior_reading(
    repository: ProcessRepository,
    root: Path,
    reference: ReviewReportRef,
    report: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    previous = repository.get(root, reference["review_id"])
    previous_context = previous.subject["manifest"]["context"]
    require(
        previous.subject["workspace"] == str(root.resolve())
        and previous.subject["manifest"]["target"] == manifest["target"]
        and previous_context["requirements"] == manifest["context"]["requirements"],
        "Previous Review must concern the same task and workspace",
    )
    prior = dict(report.get("open_prior_findings", {}))
    prior.update(
        (item["finding_id"], item)
        for item in report.get("findings", [])
        if item["severity"] in {"critical", "high"}
    )
    last_read = reference if report["pipeline_status"] == "COMPLETE" else report.get("last_read")
    delta = None
    current = manifest.get("local_snapshot")
    if last_read and current:
        read_report(repository, root, last_read)
        earlier = repository.get(root, last_read["review_id"])
        if pinned := earlier.subject["manifest"].get("local_snapshot"):
            delta = candidate_delta(root, pinned, current)
    return {"last_read": last_read, "open_prior_findings": prior, "recheck_diff": delta}


def blocked_metadata(previous: dict[str, Any]) -> dict[str, Any]:
    return {
        "previous_review": previous["reference"],
        "last_read": previous["last_read"],
        "open_prior_findings": previous["open_prior_findings"],
        "required_mutation_rechecks": previous["mutation_rechecks"],
    }


def resolved_findings(
    manifest: dict[str, Any],
    checks: dict[str, Any],
    previous: dict[str, Any],
    raw: object,
) -> tuple[dict[str, Any], list[FindingResolution]]:
    resolutions = RESOLUTIONS.validate_python(raw)
    pending = dict(previous["open_prior_findings"])
    ids = [row["finding_id"] for row in resolutions]
    require(len(set(ids)) == len(ids), "Prior finding has multiple dispositions")
    if not resolutions:
        return pending, resolutions
    diff, source_errors = load_diff_context(manifest)
    _, command_counts, receipt_errors, _ = validate_tool_results(list(checks.values()), manifest)
    require(not source_errors and not receipt_errors, "Prior finding evidence is unavailable")
    for row in resolutions:
        finding = row["finding_id"]
        require(finding in pending, "Disposition must name an outstanding prior finding")
        for item in row["evidence"]:
            accepted, error = validate_evidence(item, manifest, diff, command_counts)
            require(accepted, error or "Invalid evidence for prior finding")
        if row["status"] == "resolved":
            require(
                any(
                    item["kind"] in {"inspection", "tool", "file_operation", "binary"}
                    or item["kind"] == "source"
                    and item["side"] == "new"
                    for item in row["evidence"]
                ),
                "Prior finding resolution needs current-candidate evidence",
            )
            del pending[finding]
    return pending, resolutions
