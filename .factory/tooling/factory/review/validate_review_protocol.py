#!/usr/bin/env python3
"""Validate current-only Factory review artifacts and render one safe report."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory import file_reader
from factory.gates.catalog import core_result
from factory.gates.gate_contract import digest, evidence
from factory.review.protocol.artifact_io import load_object
from factory.review.protocol.contracts import CONFIDENCES as CONFIDENCES
from factory.review.protocol.contracts import GATE_STATUSES as GATE_STATUSES
from factory.review.protocol.contracts import (
    LENSES,
    UNIVERSAL_GATES,
    expected_gates,
    validate_manifest,
)
from factory.review.protocol.contracts import SEVERITIES as SEVERITIES
from factory.review.protocol.contracts import VERDICTS as VERDICTS
from factory.review.protocol.contracts import identity_errors as identity_errors
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.evidence import validate_evidence as validate_evidence
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.lenses import validate_finding as validate_finding

# Compatibility exports: existing imports and command entry points stay valid.
from factory.review.protocol.lenses import (
    validate_lens,
)
from factory.review.protocol.qa import (
    apply_qa,
)
from factory.review.protocol.shapes import NormalizedFinding, ProtocolResult
from factory.review.receipt_view import command_metadata
from factory.review.render_review_report import render_report

PROTOCOL_RESULT = TypeAdapter[ProtocolResult](ProtocolResult)


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--lens-output", type=Path, action="append", required=True)
    parser.add_argument("--tool-result", type=Path, action="append", default=[])
    parser.add_argument("--qa-output", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report-output", type=Path, required=True)
    return parser


def parse_args() -> argparse.Namespace:
    return build_parser().parse_args()


def _collect_failing_commands(
    tools: dict[str, Any], failing_commands: list[dict[str, Any]]
) -> None:
    for tool_id, tool in tools.items():
        commands = tool.get("commands")
        if not isinstance(commands, list):
            continue
        for index, command in enumerate(commands):
            if isinstance(command, dict) and command.get("exit_code") != 0:
                failing_commands.append(
                    {"tool_id": tool_id, "command_index": index, **command_metadata(command)}
                )


def validator_sources(package: Path) -> dict[str, str]:
    """Identify each review policy module by its package-relative path."""
    return {
        path.relative_to(package).as_posix(): file_reader.read_text(path, encoding="utf-8")
        for path in package.rglob("*.py")
    }


def source_context(
    manifest: dict[str, Any],
    reader: Any,
) -> tuple[dict[str, Any], list[str]]:
    return load_diff_context(manifest, read_source=reader)


def validate_protocol(args: argparse.Namespace) -> tuple[ProtocolResult, int]:
    errors: list[str] = []
    try:
        manifest = load_object(args.manifest)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        manifest = {}
        errors.append(f"manifest: {exc}")
    from factory.review.protocol.contracts import parse_manifest

    try:
        manifest = dict(parse_manifest(manifest))
    except ValueError as exc:
        manifest = {}
        errors.append(str(exc))
    if manifest:
        errors.extend(validate_manifest(manifest))
    diff, diff_errors = source_context(manifest, getattr(args, "read_source", None))
    errors.extend(diff_errors)
    tools, tool_commands, tool_errors, tool_failures = validate_tool_results(
        args.tool_result, manifest
    )
    errors.extend(tool_errors)

    try:
        registry = expected_gates(manifest.get("scope_files", []), manifest.get("project_policy"))
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
        registry = {lens: list(gates) for lens, gates in UNIVERSAL_GATES.items()}
    lens_names: list[str] = []
    findings: list[NormalizedFinding] = []
    gate_coverage: dict[str, list[str]] = {}
    for path in args.lens_output:
        try:
            lens, valid, lens_errors, gates = validate_lens(
                load_object(path), manifest, diff, tool_commands, registry
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        errors.extend(lens_errors)
        findings.extend(valid)
        if lens is not None:
            lens_names.append(lens)
            gate_coverage[lens] = gates
    duplicates = {lens for lens, count in Counter(lens_names).items() if count > 1}
    if duplicates:
        errors.append(f"lenses: duplicate outputs {sorted(duplicates)}")
    if set(lens_names) != set(LENSES) or len(lens_names) != len(LENSES):
        errors.append("lenses: exactly three unique outputs required")

    duplicate_ids = {
        finding_id
        for finding_id, count in Counter(item["finding_id"] for item in findings).items()
        if count > 1
    }
    if duplicate_ids:
        errors.append(f"findings: duplicate IDs {sorted(duplicate_ids)}")
        findings = [item for item in findings if item["finding_id"] not in duplicate_ids]
    try:
        findings, verdict, qa_errors, notes, semantic_gap, dismissed_findings = apply_qa(
            load_object(args.qa_output), findings, manifest, diff, tool_commands, registry
        )
        errors.extend(qa_errors)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        errors.append(f"qa: {exc}")
        verdict, notes, semantic_gap, dismissed_findings = "NEEDS_WORK", [], None, []

    post_qa_duplicates = {
        finding_id
        for finding_id, count in Counter(item["finding_id"] for item in findings).items()
        if count > 1
    }
    if post_qa_duplicates:
        errors.append(f"findings: post-QA duplicate IDs {sorted(post_qa_duplicates)}")
        findings = [item for item in findings if item["finding_id"] not in post_qa_duplicates]
    merge_blocker = bool(tool_failures) or any(
        item["severity"] in {"critical", "high"} for item in findings
    )
    if tool_failures:
        verdict = "NEEDS_WORK"
    elif verdict == "APPROVE" and merge_blocker:
        errors.append("verdict: APPROVE forbidden by Critical/High finding")
        verdict = "NEEDS_WORK"
    if errors and verdict == "APPROVE":
        verdict = "NEEDS_WORK"
    if verdict != "RETHINK":
        semantic_gap = None
    complete = not errors and not tool_failures
    failing_commands: list[dict[str, Any]] = []
    _collect_failing_commands(tools, failing_commands)
    result = {
        field: manifest.get(field)
        for field in ("schema_version", "review_id", "mode", "base_sha", "head_sha", "scope_hash")
    }
    result.update(
        {
            "pipeline_status": "COMPLETE" if complete else "INCOMPLETE",
            "code_verdict": verdict if complete else None,
            "semantic_gap": semantic_gap if complete else None,
            "findings": findings,
            "dismissed_findings": dismissed_findings,
            "tool_statuses": {
                tool_id: tools[tool_id].get("status") if tool_id in tools else "MISSING"
                for tool_id in [c["id"] for c in manifest.get("checks", [])]
            },
            "tool_failures": tool_failures,
            "failing_commands": failing_commands,
            "gate_coverage": {
                lens: {"expected": registry[lens], "reported": gate_coverage.get(lens, [])}
                for lens in LENSES
            },
            "qa_notes": notes,
            "source_requirements": manifest.get("context", {}).get("requirements", []),
            "context_limitations": manifest.get("context", {}).get("limitations", []),
            "errors": errors,
        }
    )
    if not complete:
        result["stop_reason"] = "check_failed" if tool_failures else "evidence_missing"
        result["next_action"] = "diagnose_failure" if tool_failures else "obtain_evidence"
    if manifest:
        result["snapshot_id"] = manifest["snapshot_id"]
    if local := manifest.get("local_snapshot"):
        result["candidate_files"] = local["files"]
    result["gate_result"] = core_result(
        "code-review.complete",
        str(manifest.get("review_id") or args.manifest),
        digest(
            {
                "policy": manifest.get("project_policy"),
                "validators": validator_sources(Path(__file__).parent),
            }
        ),
        digest(
            [
                p
                if isinstance(p, dict)
                else file_reader.read_text(Path(p), encoding="utf-8")
                if Path(p).is_file()
                else "MISSING"
                for p in [args.manifest, args.qa_output, *args.lens_output, *args.tool_result]
            ]
        ),
        [
            evidence(
                "review-protocol",
                "PASS" if complete else "BLOCKED",
                "; ".join([*errors, *tool_failures])
                or "Review report complete; code verdict is separate",
                [str(manifest.get("review_id") or args.manifest)],
            )
        ],
    )
    return PROTOCOL_RESULT.validate_python(result), 0 if complete else 2


def main() -> int:
    return run(parse_args())


def run(args: argparse.Namespace) -> int:
    result, exit_code = validate_protocol(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    render_report(args.report_output, result)
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
