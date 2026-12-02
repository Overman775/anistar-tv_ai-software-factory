"""Verify publication-only behavior effects and references to delivered instructions."""

from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter

from factory.processes.records import ProcessRun
from factory.review.materials import CandidateMaterial
from factory.review.protocol.contracts import sha256_text
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.evidence import quote_matches, validate_evidence, validate_tool_results
from factory.review.protocol.shapes import BehaviorEffect, RuleReference

EFFECTS = TypeAdapter(list[BehaviorEffect])


def _rule_text(
    reference: RuleReference,
    worker_rules: list[dict[str, Any]],
    package: dict[str, Any],
    materials: CandidateMaterial,
) -> str | None:
    if not materials.permits(reference["path"], reference["side"]):
        return None
    if reference["layer"] == "worker":
        for rule in worker_rules:
            if rule["source"] == reference["source"] and rule["sha256"] == reference["text_sha256"]:
                text = rule.get("content")
                return text if isinstance(text, str) else None
        return None
    location = {key: value for key, value in reference.items() if key not in {"quote", "line"}}
    if any(
        all(entry[field] == value for field, value in location.items())
        for entry in package.get("matches", [])
    ):
        text = package["texts"].get(reference["text_sha256"])
        return text if isinstance(text, str) else None
    return None


def saved_rule(
    run: ProcessRun,
    path: str,
    side: str,
    digest: str,
) -> dict[str, Any]:
    if side not in {"old", "new"}:
        raise ValueError("Choose old or new for a saved Review rule")
    materials = CandidateMaterial(run, Path(run.subject["workspace"]))
    if not materials.permits(path, cast(Literal["old", "new"], side)):
        raise ValueError("Path outside permitted Review material")
    package = run.state.facts.get("rule_package", {})
    for item in package.get("matches", []):
        if (item["path"], item["side"], item["text_sha256"]) == (path, side, digest):
            return {**item, "text": package["texts"][digest]}
    for rule in materials.worker_rules():
        if rule["sha256"] == digest:
            return {
                "path": path,
                "side": side,
                "layer": "worker",
                "source": rule["source"],
                "text_sha256": digest,
                "text": rule["content"],
            }
    raise ValueError("The saved Review ticket contains no matching rule")


def enrich(
    run: ProcessRun,
    manifest: dict[str, Any],
    report: dict[str, Any],
    qa: dict[str, Any],
) -> list[str]:
    materials = CandidateMaterial(run, Path.cwd())
    package = run.state.facts.get("rule_package", {})
    warnings = []
    worker_rules = materials.worker_rules()
    findings = [
        *report.get("findings", []),
        *(row["finding"] for row in report.get("dismissed_findings", [])),
    ]
    for finding in findings:
        reference = finding.get("rule_reference")
        if not reference:
            continue
        text = _rule_text(reference, worker_rules, package, materials)
        if (
            text is None
            or sha256_text(text) != reference["text_sha256"]
            or not quote_matches(text, reference["line"], reference["quote"])
        ):
            finding.pop("rule_reference")
            warning = {
                "finding_id": finding["finding_id"],
                "reason": "The quote or position does not resolve to the delivered instruction",
            }
            if materials.permits(reference["path"], reference["side"]):
                warning.update(path=reference["path"], side=reference["side"])
                try:
                    saved = saved_rule(
                        run, reference["path"], reference["side"], reference["text_sha256"]
                    )
                except ValueError:
                    pass
                else:
                    warning.update(
                        source=saved["source"],
                        text_sha256=saved["text_sha256"],
                        saved_text=True,
                    )
            warnings.append(warning)
    if warnings:
        report["rule_warnings"] = warnings

    diff, errors = load_diff_context(manifest, read_source=materials.text)
    checks = [bucket[-1] for bucket in run.state.facts.get("checks", {}).values() if bucket]
    _, command_counts, _, _ = validate_tool_results(checks, manifest)
    requirements = {row["id"] for row in manifest["context"]["requirements"]}
    effects = []
    for row in EFFECTS.validate_python(qa.get("effects", [])):
        if row["requirement_id"] not in requirements:
            errors.append("A confirmed behavior effect must name an accepted requirement")
            continue
        invalid = [
            reason
            for item in row["evidence"]
            for okay, reason in [validate_evidence(item, manifest, diff, command_counts)]
            if not okay
        ]
        if invalid or all(item["kind"] == "requirement" for item in row["evidence"]):
            errors.extend(invalid or ["A confirmed behavior effect needs primary evidence"])
        else:
            effects.append(row)
    if effects:
        report["behavior_effects"] = effects
        notes = report.setdefault("qa_notes", [])
        for row in effects:
            if row["description"] not in notes:
                notes.append(row["description"])
    return errors
