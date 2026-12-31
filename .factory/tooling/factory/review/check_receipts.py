"""Capture command evidence and apply the same verdict to fresh and sealed Review stages."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter, ValidationError

from factory.checks.command import literal_make_target
from factory.checks.contracts import ExecutableCheck
from factory.review.check_receipt_contract import CheckSelection, CheckStageResult, ReportedStage
from factory.review.command_plan import resolve_command
from factory.runtime.commands import verification
from factory.runtime.commands.process import exit_error
from factory.runtime.workflow_core import graph_identity

_SELECTION = TypeAdapter[CheckSelection](CheckSelection)
STAGES = TypeAdapter[list[CheckStageResult]](list[CheckStageResult])
ANISTAR_CHECK_STAGES = [
    "prepare",
    "format-check",
    "analyze",
    "dcm",
    "unit",
    "goldens",
    "tooling",
    "version",
]


def requires_selection(spec: Mapping[str, Any]) -> bool:
    return spec.get("kind") == "tests" or bool(spec["execution"].get("selection_files"))


def mode_for(spec: Mapping[str, Any]) -> Literal["full", "filtered"]:
    return verification.selection_mode(spec["execution"])


def capture_evidence(
    logs: list[Path],
    directory: Path,
    start: float,
    exit_code: int | None,
    spec: Mapping[str, Any],
) -> tuple[CheckSelection | None, list[verification.Verification]]:
    """Both streams describe one command, including failed or incomplete test discovery."""
    result_format = spec["execution"].get("result_format")
    if not result_format:
        selection, error = verification.marker_selection(_SELECTION.validate_json, *logs)
        if error:
            return None, [verification.invalid_report(error)]
        if selection is None and not requires_selection(spec):
            return None, []
    observed = verification.capture(
        logs[0], directory, start, exit_code, result_format=result_format, stderr=logs[1]
    )
    if result_format:
        return verification.observed_selection(observed, mode_for(spec)), observed
    if selection and len(observed) == 1 and observed[0]["suite"] == "unittest":
        observed[0]["scope"] = selection["mode"]
    return selection, [
        item
        for item in observed
        if item["suite"] != "unknown" or item["counts"] or item["result"] == "BLOCKED"
    ]


def reported_stages(
    captured: list[verification.Verification],
    expected: list[str],
    instance: str,
    reason: str | None,
) -> list[ReportedStage]:
    by_suite: dict[str, verification.Verification] = {}
    for item in captured:
        label = item["suite"]
        if label in by_suite:
            by_suite[label] = {
                **item,
                "result": "BLOCKED",
                "diagnostics": [*item["diagnostics"], "Duplicate suite result"],
            }
        else:
            by_suite[label] = item
    return [
        {
            "id": label,
            "execution_id": stage_execution_id(instance, label),
            "status": by_suite[label]["result"]
            if label in by_suite
            else "NOT_RUN"
            if reason
            else "BLOCKED",
            "observation": by_suite.get(label),
        }
        for label in dict.fromkeys([*expected, *by_suite])
    ]


def selection_error(
    spec: dict[str, Any],
    selection: CheckSelection | None,
    scope: dict[str, str],
    observations: list[ReportedStage],
) -> str | None:
    reported = [row["observation"] for row in observations if row["observation"] is not None]
    error = verification.selection_error(
        cast(ExecutableCheck, spec), selection, scope, reported, composite_stage=True
    )
    if error:
        return error
    assert selection is not None
    if expected := spec.get("followup_test"):
        completed = selection.get("tests", [])
        skipped = selection.get("skipped_tests", [])
        if (
            len(completed) != selection["completed"]
            or len(skipped) != selection.get("skipped", 0)
            or not all(verification.test_id_matches(case, expected) for case in completed + skipped)
        ):
            return f"Test selection does not establish completion of {expected}"
    return None


def test_failure_error(spec: dict[str, Any], observations: list[ReportedStage]) -> str | None:
    if not spec.get("followup_test") and not literal_make_target(spec["execution"]):
        return None
    if any(
        (record := stage["observation"]) is not None
        and record["result"] == "FAIL"
        and (
            record.get("complete") is True
            if verification.is_filtered_make(spec["execution"])
            else record["counts"].get("failures", 0) > 0 and record.get("complete") is not False
        )
        for stage in observations
    ):
        return None
    return "No completed assertion failure for the requested test"


def reported_ids(spec: Mapping[str, Any]) -> list[str]:
    execution = spec["execution"]
    if execution.get("result_format") == "anistar-quality" and execution["argv"] == [
        "fvm",
        "dart",
        "run",
        "melos",
        "run",
        "check",
    ]:
        return ANISTAR_CHECK_STAGES
    return []


def stage_execution_id(attempt_id: str, stage_id: str) -> str:
    return graph_identity([attempt_id, stage_id])


def observed_status(
    spec: dict[str, Any],
    scope: dict[str, str],
    exit_code: int | None,
    error: str | None,
    selection: CheckSelection | None,
    observations: list[ReportedStage],
) -> tuple[Literal["PASS", "FAIL", "BLOCKED"], str | None]:
    """Classify the captured evidence identically at execution and receipt audit."""
    if cause := error or exit_error(exit_code):
        return "BLOCKED", cause
    if selection is not None and (selection["selected"] == 0 or selection["completed"] == 0):
        return "BLOCKED", "Zero executed tests"
    if (selection is not None or requires_selection(spec)) and (
        issue := selection_error(spec, selection, scope, observations)
    ):
        return "BLOCKED", issue
    if (expected := reported_ids(spec)) and [row["id"] for row in observations] != expected:
        return "BLOCKED", "Unexpected reported stage"
    if any(
        row["status"] == "BLOCKED"
        or (exit_code == 0 and (row["status"] != "PASS" or row["observation"] is None))
        for row in observations
    ):
        return "BLOCKED", "Missing or inconsistent stage results"
    reported = [row["observation"] for row in observations if row["observation"] is not None]
    if issue := verification.observation_error(spec["execution"], reported, passed=exit_code == 0):
        return "BLOCKED", issue
    if exit_code != 0:
        if issue := test_failure_error(spec, observations):
            return "BLOCKED", issue
        return "FAIL", f"Command exited {exit_code}"
    return "PASS", None


def _audit_stage(
    stage: CheckStageResult,
    spec: dict[str, Any],
    attempt_id: str,
    commands: list[dict[str, Any]],
    scope: dict[str, str],
) -> str | None:
    index = stage["command_index"]
    status = stage["status"]
    expected = spec["execution"]
    stage_id = stage_execution_id(attempt_id, spec["id"])
    if (stage["id"], stage["execution_id"]) != (spec["id"], stage_id):
        return "stage differs from the pinned attempt"
    if (timing := stage.get("timing")) and (
        stage["launched"] is not True or timing["end"] < timing["start"]
    ):
        return "invalid physical stage timing"
    if status == "NOT_RUN":
        return (
            None
            if index is None and stage["launched"] is False and stage["reason"]
            else "invalid skipped stage"
        )
    if index is None or index >= len(commands):
        return "missing stage command"
    command = commands[index]
    if any(command.get(key) != expected[key] for key in ("argv", "cwd", "timeout_seconds")):
        return "command differs from pinned plan"
    if status in {"PASS", "FAIL"}:
        resolved, issue = observed_status(
            spec,
            scope,
            command["exit_code"],
            command.get("error"),
            stage["selection"],
            stage["observations"],
        )
        if resolved != status:
            return issue or "stage status contradicts its command"
        if (status == "PASS") != (stage["reason"] is None):
            return "stage status contradicts its reason"
        if stage["launched"] is not True and not stage.get("reused_from"):
            return "stage requires an observed execution"
        if set(stage["log_hashes"]) != {"stdout_path", "stderr_path"}:
            return "observed command lacks retained log identity"
    elif not stage["reason"]:
        return "blocked stage lacks its reason"
    if status in {"PASS", "FAIL"} and expected.get("runner") == "factory-check":
        provenance = stage.get("provenance")
        if (
            not provenance
            or provenance["kind"] != "factory-check"
            or not {
                "dev_requirements_sha256",
                "makefile_sha256",
                "devtools_sha256",
                "installed_tests_sha256",
                "report_path",
                "report_sha256",
                "stages",
            }
            <= provenance.keys()
        ):
            return "factory check lacks trusted runner and report identity"
    expected_ids = (
        stage.get("provenance", {}).get("stages", [])
        if expected.get("runner") == "factory-check" and status in {"PASS", "FAIL"}
        else reported_ids(spec)
    )
    return reported_error(
        stage_id, stage["observations"], expected_ids, blocked=status == "BLOCKED"
    )


def reported_error(
    stage_id: str, observed: list[ReportedStage], expected: list[str], *, blocked: bool
) -> str | None:
    labels = [item["id"] for item in observed]
    if expected and (labels[: len(expected)] if blocked else labels) != expected:
        return "missing expected reported stage"
    if len(set(labels)) != len(labels) or any(
        item["execution_id"] != stage_execution_id(stage_id, item["id"])
        or (
            item["observation"] is not None
            and (
                item["id"] != item["observation"]["suite"]
                or item["status"] != item["observation"]["result"]
            )
        )
        for item in observed
    ):
        return "reported stage differs from the pinned attempt"
    return None


def receipt_errors(manifest: Mapping[str, Any], result: Mapping[str, Any]) -> list[str]:
    tool_id = result["tool_id"]
    try:
        stages = STAGES.validate_python(result.get("stages"))
    except ValidationError:
        return ["missing or invalid audited stage receipts"]
    attempt_id = result.get("attempt_id")
    if not isinstance(attempt_id, str) or not result.get("input_hash"):
        return ["missing attempt or input identity"]
    plan = resolve_command(manifest, tool_id)
    if result.get("plan_hash") != plan.digest or len(stages) != len(plan.stages):
        return ["stage receipts differ from pinned plan"]
    commands = result["commands"]
    scope = plan.sealed_scope()
    errors = [
        f"{stage['id']}: {error}"
        for stage, spec in zip(stages, plan.stages, strict=True)
        if (error := _audit_stage(stage, spec, attempt_id, commands, scope))
    ]
    indexes = [stage["command_index"] for stage in stages if stage["command_index"] is not None]
    if indexes != list(range(len(commands))):
        errors.append("command list does not map once to each executed stage")
    statuses = [stage["status"] for stage in stages]
    stop = next((index for index, status in enumerate(statuses) if status != "PASS"), len(stages))
    if any(status != "NOT_RUN" for status in statuses[stop + 1 :]):
        errors.append("a stage ran after an unsuccessful prerequisite")
    expected = "PASS" if stop == len(stages) else statuses[stop]
    if expected != result["status"]:
        errors.append("check status disagrees with stage outcomes")
    return errors


def scenario_is_covered(result: Mapping[str, Any], stage_id: str, scenario: str) -> bool:
    """Only an observed exact test identity can satisfy a behavioral claim."""
    for stage in result.get("stages", []):
        if stage["id"] == stage_id and stage["status"] == "PASS":
            selection = stage.get("selection")
            return bool(
                selection
                and verification.consistent_test_ids(selection)
                and any(
                    verification.test_id_matches(case, scenario)
                    for case in selection.get("tests", [])
                )
            )
    return False
