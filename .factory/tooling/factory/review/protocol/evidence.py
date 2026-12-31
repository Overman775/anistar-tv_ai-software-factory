"""Review evidence and tool-result validation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from factory.review.check_receipts import receipt_errors
from factory.review.protocol.artifact_io import Document, load_object
from factory.review.protocol.contracts import (
    feature_bytes,
    identity_errors,
)
from factory.review.protocol.shapes import (
    CommandResult,
    CompletedTool,
    Evidence,
    Inspection,
    SourceEvidence,
    ToolResult,
)
from factory.review.source_lines import source_lines
from factory.validation import validation_message

EVIDENCE = TypeAdapter[Evidence](Evidence)
TOOL_RESULT = TypeAdapter[ToolResult](ToolResult)
COMMAND_RESULT = TypeAdapter[CommandResult](CommandResult)


def command_outcome(
    commands: list[CommandResult],
) -> tuple[Literal["PASS", "FAIL", "BLOCKED"], list[tuple[int, str]]]:
    exits: list[int] = []
    blocked = False
    invalid: list[tuple[int, str]] = []
    for index, command in enumerate(commands):
        exit_code, error = command["exit_code"], command.get("error")
        if error is not None:
            if exit_code is not None:
                invalid.append((index, "invalid execution error"))
            blocked = True
        elif exit_code is None:
            invalid.append((index, "exit_code required"))
        else:
            exits.append(exit_code)
    return (
        "FAIL" if any(code != 0 for code in exits) else "BLOCKED" if blocked else "PASS"
    ), invalid


def _source_text(
    path: str, side: Literal["old", "new"], manifest: dict[str, Any], diff: dict[str, Any]
) -> str:
    if read := diff.get("read_source"):
        return str(read(path, side))
    if side == "new" and path in manifest.get("source_evidence", {}):
        return str(manifest["source_evidence"][path]["content"])
    if side != "new" or manifest.get("mode") != "feature":
        raise ValueError("Source citation requires an available authorized pinned file")
    raw = feature_bytes(manifest, path)
    try:
        return "\0" if b"\x00" in raw else raw.decode("utf-8")
    except UnicodeDecodeError:
        return "\0"


def _validate_binary_evidence(
    path: str, manifest: dict[str, Any], diff: dict[str, Any]
) -> tuple[bool, str]:
    if manifest.get("mode") == "feature":
        try:
            is_binary = _source_text(path, "new", manifest, diff) == "\0"
        except OSError, ValueError:
            is_binary = False
        if not is_binary:
            return False, "feature binary evidence does not resolve to binary content"
    if manifest.get("mode") != "feature" and path not in diff["binary"]:
        return False, "binary evidence has no matching diff section"
    return True, ""


def quote_matches(text: str, line: int, quote: str) -> bool:
    rows = [row.removesuffix("\r") for row in source_lines(text)]
    expected = [row.removesuffix("\r") for row in source_lines(quote)]
    actual = rows[line - 1 : line - 1 + len(expected)]
    return (
        bool(expected) and len(actual) == len(expected) and "\n".join(expected) in "\n".join(actual)
    )


def _quote_evidence(
    evidence: SourceEvidence | Inspection, manifest: dict[str, Any], diff: dict[str, Any]
) -> tuple[bool, str]:
    path, side = evidence["path"], evidence.get("side", "new")
    quote = evidence.get("quote")
    assert quote is not None
    location = f"(side={side}, {path!r}:{evidence['line']})"
    try:
        text = _source_text(path, side, manifest, diff)
    except OSError, ValueError:
        return False, f"source citation requires an available authorized pinned file {location}"
    if not quote_matches(text, evidence["line"], quote):
        return (
            False,
            f"source citation does not match the quoted line range on the pinned side {location}",
        )
    return True, ""


def validate_evidence(
    raw: object,
    manifest: dict[str, Any],
    diff: dict[str, Any],
    tool_commands: dict[str, int],
) -> tuple[bool, str]:
    try:
        evidence = EVIDENCE.validate_python(raw)
    except ValidationError as exc:
        return False, validation_message("Invalid evidence", exc, EVIDENCE)
    if evidence["kind"] == "requirement":
        known = {r["id"] for r in manifest.get("context", {}).get("requirements", [])}
        requirement_id = evidence.get("requirement_id")
        return (True, "") if requirement_id in known else (False, "unknown requirement evidence")
    if evidence["kind"] in {"source", "inspection"} and "quote" in evidence:
        return _quote_evidence(evidence, manifest, diff)
    if evidence["kind"] == "inspection":
        path = evidence["path"]
        record = manifest.get("source_evidence", {}).get(path)
        if record is None or evidence["line"] > len(source_lines(record["content"])):
            return False, "inspection outside pinned source evidence"
        return True, ""
    if evidence["kind"] == "tool":
        tool_id = evidence["tool_id"]
        if tool_id not in tool_commands or evidence["command_index"] >= tool_commands[tool_id]:
            return False, "tool evidence points outside validated parent results"
        return True, ""
    path = evidence["path"]
    if path not in manifest.get("scope_files", []):
        return False, "evidence path outside scope"
    if manifest.get("mode") == "feature" and not diff.get("feature_sources_valid", False):
        return False, "feature evidence invalid after source drift"
    if evidence["kind"] == "file_operation":
        if manifest.get("mode") == "feature":
            return False, "file operation evidence requires authoritative branch/PR diff"
        record = {key: value for key, value in evidence.items() if key not in {"path", "kind"}}
        if record not in diff.get("file_operations", {}).get(path, []):
            return False, "file operation evidence does not match authoritative diff metadata"
        return True, ""
    if evidence["kind"] == "binary":
        return _validate_binary_evidence(path, manifest, diff)
    line, side = evidence["line"], evidence["side"]
    if manifest.get("mode") == "feature":
        try:
            text = _source_text(path, side, manifest, diff)
            line_count = len(source_lines(text)) if text != "\0" else 0
        except OSError, ValueError:
            line_count = 0
        if side != "new" or line > line_count:
            return False, "feature source evidence does not resolve"
    elif (path, line) not in diff[side]:
        return False, "source evidence does not resolve to changed diff line"
    return True, ""


def _audited_receipt(
    manifest: dict[str, Any], value: CompletedTool, label: str
) -> tuple[int | None, bool, list[str]]:
    errors = receipt_errors(manifest, value)
    if errors:
        return None, False, [f"{label}: {problem}" for problem in errors]
    stages = value.get("stages", [])
    count = sum(stage["status"] in {"PASS", "FAIL"} for stage in stages)
    if value["status"] == "BLOCKED":
        blocked = next(stage for stage in stages if stage["status"] == "BLOCKED")
        return count, False, [f"{label}: {blocked['id']}: {blocked['reason']}"]
    return count, value["status"] == "FAIL", []


def validate_tool_results(
    paths: Sequence[Document],
    manifest: dict[str, Any],
) -> tuple[dict[str, ToolResult], dict[str, int], list[str], list[str]]:
    planned = {c["id"]: c for c in manifest.get("checks", [])}
    results: dict[str, ToolResult] = {}
    command_counts: dict[str, int] = {}
    errors: list[str] = []
    failures: list[str] = []
    for path in paths:
        try:
            value = TOOL_RESULT.validate_python(load_object(path))
        except ValidationError as exc:
            errors.append(validation_message(f"Invalid tool result {path}", exc, TOOL_RESULT))
            continue
        except (OSError, ValueError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        tool_id = value["tool_id"]
        label = f"tool {tool_id}"
        local = identity_errors(value, manifest, label)
        if tool_id not in planned:
            local.append(f"{label}: unknown tool_id")
        elif tool_id in results:
            local.append(f"{label}: duplicate result")
        if local:
            errors.extend(local)
            continue
        results[tool_id] = value
        if value["status"] == "NOT_APPLICABLE":
            errors.append(f"{label}: planned command cannot be waived")
            continue
        if value["status"] == "NOT_RUN":
            errors.append(f"{label}: NOT_RUN")
            continue
        count, failed, audit = _audited_receipt(manifest, value, label)
        errors.extend(audit)
        if count is not None:
            command_counts[tool_id] = count
        if failed:
            failures.append(tool_id)
    errors.extend(
        f"tool {tool_id}: missing result" for tool_id in sorted(set(planned) - set(results))
    )
    return results, command_counts, errors, sorted(set(failures))
