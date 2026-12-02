"""Exact, immutable report references shared by Review and Implement."""

from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.processes.records import ProcessRepository, ProcessRun
from factory.review.protocol.shapes import ReviewReportRef
from factory.review.rule_package import pinned_policy
from factory.runtime.workflow_core import graph_identity, require

REFERENCE = TypeAdapter[ReviewReportRef](ReviewReportRef)


def versioned_report(
    run: ProcessRun, version: int | None = None
) -> tuple[ReviewReportRef, dict[str, Any]]:
    final = run.state.facts.get("final", [])
    number = version if version is not None else len(final)
    require(1 <= number <= len(final), "Code Review report version is unavailable")
    result = dict(final[number - 1]["result"])
    ref = REFERENCE.validate_python(
        {
            "review_id": run.run_id,
            "version": number,
            "snapshot_id": result["snapshot_id"],
            "sha256": graph_identity(result),
        }
    )
    return ref, result


def read_report(repo: ProcessRepository, root: Path, reference: ReviewReportRef) -> dict[str, Any]:
    ref = REFERENCE.validate_python(reference)
    run = repo.get(root, ref["review_id"])
    require(run.process == "code-review", "Report ID belongs to another process")
    pinned_policy(run)
    actual, result = versioned_report(run, ref["version"])
    require(actual == ref, "Code Review report does not match its accepted reference")
    return result
