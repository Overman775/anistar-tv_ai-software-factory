"""Page a pinned Git diff by operation, preserving old and new line coordinates."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from factory.processes.records import ProcessRun
from factory.review import group_reading, grouping
from factory.review.grouping_records import Operation, Side
from factory.review.protocol.diff import _read_header
from factory.runtime.workflow_core import require

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _sections(diff: str) -> Iterator[list[str]]:
    section: list[str] = []
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            if section:
                yield section
            section = []
        if section or line.startswith("diff --git "):
            section.append(line)
    if section:
        yield section[:-1] if not section[-1] else section


def _match(section: list[str], operation: Operation) -> bool:
    old, new = _read_header(section[0])
    role = (
        "add"
        if any(line.startswith("new file mode ") for line in section)
        else "delete"
        if any(line.startswith("deleted file mode ") for line in section)
        else "rename"
        if old != new
        else "modify"
    )
    return (
        role == operation["kind"]
        and (operation["old"] is None or old == operation["old"])
        and (operation["new"] is None or new == operation["new"])
    )


def _positions(section: list[str]) -> Iterator[tuple[int | None, int | None]]:
    old = new = None
    for line in section:
        left = right = None
        if line.startswith("diff --git "):
            old = new = None
        elif matched := HUNK.match(line):
            old, new = map(int, matched.groups())
        elif old is not None and new is not None:
            if line.startswith(("-", " ")):
                left, old = old, old + 1
            if line.startswith(("+", " ")):
                right, new = new, new + 1
        yield left, right


def _single_section(sections: list[list[str]], operation: Operation) -> list[str]:
    matches = [section for section in sections if _match(section, operation)]
    require(len(matches) == 1, "Cannot bind Review operation to a unique diff section")
    section = matches[0]
    if "GIT binary patch" in section:
        return section[: section.index("GIT binary patch") + 1]
    return section


def _readable_section(diff: str, operation: Operation) -> list[str]:
    sections = list(_sections(diff))
    if operation["kind"] != "rename" or any(_match(section, operation) for section in sections):
        return _single_section(sections, operation)
    # Local capture preserves both endpoints even when its canonical patch uses
    # separate sections to replay a replacement as Git delete and add.
    removed: Operation = {**operation, "kind": "delete", "new": None}
    added: Operation = {**operation, "kind": "add", "old": None}
    return [*_single_section(sections, removed), *_single_section(sections, added)]


def read_diff(
    run: ProcessRun,
    group_id: str,
    number: int,
    diff: str,
    *,
    start: int = 1,
    end: int | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    require(start > 0 and (end is None or end >= start), "Invalid Review diff range")
    require(0 < limit <= 500, "Review diff limit must be between 1 and 500 lines")
    require(number in grouping.permitted_numbers(run, group_id), "Operation outside Review group")
    saved = grouping.state(run)
    operation = saved["operations"][number - 1]
    require(operation["kind"] != "feature", "Feature Review uses current source text")
    section = _readable_section(diff, operation)
    requested_end = min(end if end is not None else len(section), len(section))
    stop = min(requested_end, start + limit - 1)
    content = "\n".join(section[start - 1 : stop])
    next_start = stop + 1 if stop < requested_end else None
    positions = list(_positions(section))[start - 1 : stop]
    sides: tuple[Side, ...] = ("old", "new")
    receipts = []
    for side_index, side in enumerate(sides):
        if (path := operation[side]) is not None:
            found = [line for row in positions if (line := row[side_index]) is not None]
            spans = grouping.line_ranges(side, found)
            receipts.append(
                group_reading.record_read(
                    run, group_id, number, path, side, spans, content, next_start=next_start
                )
            )
    return {
        "snapshot_id": saved["snapshot_id"],
        "operation": number,
        "start": start,
        "position_unit": "diff_lines",
        "next_start": next_start,
        "truncated": next_start is not None,
        "sides": [{key: value for key, value in row.items() if key != "text"} for row in receipts],
        "text": content,
    }
