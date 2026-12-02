"""Verify required reading of test material from receipts on the main ticket."""

from pathlib import Path

from factory.processes.records import ProcessRun
from factory.review import grouping
from factory.review.materials import CandidateMaterial
from factory.review.source_lines import source_lines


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
    context = saved["operations"][saved["primary_count"] :]
    if not isinstance(decisions, dict):
        return ["Test context decisions must be keyed by operation number"]
    for index, row in enumerate(saved["operations"], 1):
        old, new = row["old"], row["new"]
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
        elif row in context and new and row["kind"] in {"add", "modify", "rename"}:
            decision = decisions.get(str(index))
            if (
                not isinstance(decision, dict)
                or decision.get("relation") not in {"explained", "unclear"}
                or not str(decision.get("reason") or "").strip()
            ):
                issues.append(f"Record the test's relation to the task (operation {index})")
            elif decision["relation"] == "unclear" and not all(
                _covered(line["start"], line["end"], before if line["side"] == "old" else after)
                for line in saved["ranges"][str(index)]
            ):
                issues.append(f"Read the changed test fragments (operation {index})")
    return issues
