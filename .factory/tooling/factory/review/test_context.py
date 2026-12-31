"""Verify required reading of test material from receipts on the main ticket."""

from pathlib import Path
from typing import Any

from factory.processes.records import ProcessRun
from factory.review import group_reading, grouping
from factory.review.grouping_records import TEST_READ, validate
from factory.review.materials import CandidateMaterial
from factory.review.source_lines import source_lines
from factory.runtime.workflow_core import require


def context_tests(run: ProcessRun) -> dict[int, str]:
    saved = grouping.get(run)
    if saved is None:
        return {}
    return {
        index: row["new"]
        for index, row in enumerate(saved["operations"], 1)
        if index > saved["primary_count"]
        and row["kind"] in {"add", "modify", "rename"}
        and row["new"]
    }


def read_test(run: ProcessRun, value: object) -> dict[str, Any]:
    request = validate(TEST_READ, value, "Invalid Review test read")
    number = request["operation"]
    operations = grouping.state(run)["operations"]
    require(
        number <= len(operations) and operations[number - 1]["role"] == "test",
        "Expected an assigned test operation",
    )
    return group_reading.read_file(
        run, "main", **request, read_source=CandidateMaterial(run, Path.cwd()).text
    )


def _covered(first: int, last: int, ranges: list[tuple[int, int]]) -> bool:
    for start, end in sorted(ranges):
        if start <= first:
            first = max(first, end + 1)
    return first > last


def reading_errors(run: ProcessRun, decisions: object) -> list[str]:
    saved = grouping.get(run)
    if saved is None:
        return []
    materials = CandidateMaterial(run, Path.cwd())
    issues = []
    context = context_tests(run)
    if not isinstance(decisions, dict) or decisions.keys() != {str(i) for i in context}:
        return ["Test context decisions must be keyed by operation number"]
    for index, row in enumerate(saved["operations"], 1):
        old = row["old"]
        if row["role"] != "test":
            continue
        reads = [
            line
            for read in saved["reads"].values()
            if read["group_id"] == "main" and read["operation"] == index
            for line in read["ranges"]
        ]
        before = [(line["start"], line["end"]) for line in reads if line["side"] == "old"]
        after = [(line["start"], line["end"]) for line in reads if line["side"] == "new"]
        if row["kind"] == "delete" and old:
            text = materials.text(old, "old")
            if "\0" not in text and not _covered(1, len(source_lines(text)), before):
                issues.append(f"Read the entire deleted test source on the old side: {old}")
        elif index in context:
            decision = decisions.get(str(index))
            if (
                not isinstance(decision, dict)
                or decision.keys() != {"relation", "reason"}
                or decision["relation"] not in ("explained", "unclear")
                or not isinstance(decision["reason"], str)
                or not decision["reason"].strip()
            ):
                issues.append(f"Record the test's relation to the task (operation {index})")
            elif decision["relation"] == "unclear" and not all(
                _covered(line["start"], line["end"], before if line["side"] == "old" else after)
                for line in saved["ranges"][str(index)]
            ):
                issues.append(f"Read the changed test fragments (operation {index})")
    return issues
