"""Select receipt-backed verification facts for a worker handoff."""

from pydantic import TypeAdapter

from factory.runtime.contracts import Dispatch, ReportSummary

REPORT_SUMMARY = TypeAdapter[ReportSummary](ReportSummary)


def unchanged_readiness(dispatch: Dispatch) -> bool:
    baseline = dispatch.get("initial_owned_files")
    report = dispatch.get("report")
    return bool(
        dispatch.get("attempt") == 1
        and baseline
        and report
        and report["outcome"] == "PASS"
        and report["stage_result"] == "WRITES_READY"
        and all(report["files"].get(path) == sha for path, sha in baseline.items())
    )


def initial_review_facts(report: ReportSummary) -> ReportSummary:
    """Keep verifiable delivery facts; the author's original remains accessible by its reference."""
    facts: ReportSummary = {
        "run_id": report["run_id"],
        "dispatch_id": report["dispatch_id"],
        "node_id": report["node_id"],
        "source_hash": report["source_hash"],
        "terminal": True,
        "outcome": report["outcome"],
        "summary": "Existing candidate submitted for independent assessment",
        "stage_result": report["stage_result"],
        "task_id": report["task_id"],
        "slice_id": report["slice_id"],
        "checks": report["checks"],
    }
    if "verification" in report:
        facts["verification"] = report["verification"]
    return facts
