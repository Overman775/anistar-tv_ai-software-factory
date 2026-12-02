"""Record only the ranges and authorized scope actually delivered to a Reviewer."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Literal

from factory.processes.records import ProcessRun
from factory.review import grouping
from factory.review.grouping_records import Lines, ReadReceipt, SearchReceipt, Side
from factory.review.source_lines import source_lines
from factory.runtime.workflow_core import digest, graph_identity, require

type Source = Callable[[str, Side], str]
type Targets = Callable[[Side], Sequence[str]]


def permitted_path(run: ProcessRun, group_id: str, number: int, side: Side) -> str:
    saved = grouping.state(run)
    require(number in grouping.permitted_numbers(run, group_id), "Operation outside Review group")
    path = saved["operations"][number - 1][side]
    require(path is not None, "Operation has no file on that side")
    assert path is not None
    return path


def read_file(
    run: ProcessRun,
    group_id: str,
    operation: int,
    side: Side,
    *,
    read_source: Source,
    start: int = 1,
    end: int | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    require(start > 0 and (end is None or end >= start), "Invalid Review source range")
    require(0 < limit <= 500, "Review source limit must be between 1 and 500 lines")
    path = permitted_path(run, group_id, operation, side)
    source = read_source(path, side)
    require("\0" not in source, "Review source is binary")
    lines = source_lines(source)
    requested_end = min(end if end is not None else len(lines), len(lines))
    result = lines[start - 1 : min(requested_end, start + limit - 1)]
    last = start + len(result) - 1
    content = "\n".join(result)
    ranges: list[Lines] = [{"side": side, "start": start, "end": last}] if result else []
    return record_read(
        run,
        group_id,
        operation,
        path,
        side,
        ranges,
        content,
        next_start=last + 1 if last < requested_end else None,
    )


def record_read(
    run: ProcessRun,
    group_id: str,
    operation: int,
    path: str,
    side: Side,
    ranges: list[Lines],
    content: str,
    *,
    next_start: int | None,
) -> dict[str, Any]:
    saved = grouping.state(run)
    row: ReadReceipt = {
        "snapshot_id": saved["snapshot_id"],
        "group_id": group_id,
        "operation": operation,
        "path": path,
        "side": side,
        "ranges": ranges,
        "truncated": next_start is not None,
        "next_start": next_start,
        "sha256": digest(content.encode("utf-8")),
    }
    key = graph_identity(row)
    saved["reads"][key] = row
    return {**row, "receipt": key, "text": content}


def _search_path(
    path: str, side: Side, pattern: str, limit: int, read_source: Source
) -> tuple[list[dict[str, Any]], int | None]:
    source = read_source(path, side)
    if "\0" in source:
        return [], None
    matches: list[dict[str, Any]] = []
    for line, text in enumerate(source_lines(source), 1):
        if pattern in text:
            if len(matches) == limit:
                return matches, line
            matches.append({"path": path, "side": side, "line": line, "text": text})
    return matches, None


def search(
    run: ProcessRun,
    group_id: str,
    pattern: str,
    side: Side,
    scope: Literal["group", "allowed"],
    *,
    read_source: Source,
    allowed_targets: Targets,
    limit: int = 100,
) -> dict[str, Any]:
    require(bool(pattern.strip()) and "\0" not in pattern, "Invalid Review search query")
    require(0 < limit <= 500, "Review search limit must be between 1 and 500 results")
    saved = grouping.state(run)
    paths = (
        sorted(set(allowed_targets(side)))
        if scope == "allowed"
        else sorted(
            {
                path
                for number in grouping.permitted_numbers(run, group_id)
                if (path := saved["operations"][number - 1][side]) is not None
            }
        )
    )
    searched = []
    matches: list[dict[str, Any]] = []
    partial = None
    next_line = None
    outcome: Literal["complete", "truncated", "error"] = "complete"
    for path in paths:
        try:
            found, next_line = _search_path(path, side, pattern, limit - len(matches), read_source)
        except OSError, ValueError:
            outcome = "error"
            partial = path
            next_line = None
            break
        matches.extend(found)
        if next_line is not None:
            outcome = "truncated"
            partial = path
            break
        searched.append(path)
    row: SearchReceipt = {
        "snapshot_id": saved["snapshot_id"],
        "group_id": group_id,
        "pattern": pattern,
        "side": side,
        "scope": scope,
        "paths": searched,
        "partial_path": partial,
        "next_line": next_line,
        "status": outcome,
        "matches": len(matches),
        "sha256": graph_identity(matches),
    }
    key = graph_identity(row)
    saved["searches"][key] = row
    return {**row, "receipt": key, "results": matches}
