"""Select and verify commands for a pinned final Review snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal, cast

from pydantic import ConfigDict, TypeAdapter, ValidationError

from factory.checks.command import literal_make_target, validate_execution
from factory.checks.contracts import ExecutableCheck
from factory.decisions.decision_contract import validate_answers
from factory.project.contracts import ProjectData
from factory.project.profile_io import validate_snapshot
from factory.project.profile_rules import matches, relative, require, review_followup_commands
from factory.review.check_receipt_contract import CheckSelection, CheckStageResult, ReportedStage
from factory.review.protocol.shapes import AdditionalCheck
from factory.runtime.commands import verification
from factory.runtime.workflow_core import graph_identity
from factory.validation import validation_message

Applicability = Literal["required", "excluded", "unresolved"]
STAGES = TypeAdapter[list[CheckStageResult]](list[CheckStageResult])
ADDITIONAL_CHECKS = TypeAdapter[list[AdditionalCheck]](
    list[AdditionalCheck], config=ConfigDict(strict=True)
)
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


def selected_commands(
    manifest: Mapping[str, Any], profile: ProjectData
) -> tuple[list[dict[str, Any]], dict[str, Applicability]]:
    checks: list[dict[str, Any]] = []
    decisions = validate_answers(profile.get("decisions", []), manifest.get("policy_decisions", {}))
    scope = manifest["scope_files"]
    if rows := manifest.get("selection"):
        from factory.review.selection import paths

        scope = paths(rows)
    applicability: dict[str, Applicability] = {}
    verified = set(manifest.get("implement_verified_checks", []))
    for gate in profile.get("gates", []):
        own_gate = "code-review.complete" in gate["at"]
        final_gate = "implement.verify" in gate["at"]
        if not own_gate and not final_gate:
            continue
        for item in gate.get("checks", []):
            if item["kind"] == "observation" or (not own_gate and item["level"] != "final"):
                continue
            if not matches(item.get("for", {}), process="code-review", scope=scope):
                continue
            if decision := item.get("decision"):
                answer = decisions.get(decision)
                applicability[decision] = (
                    "unresolved"
                    if answer is None
                    else "required"
                    if answer["value"]
                    else "excluded"
                )
                if applicability[decision] == "excluded":
                    continue
            if (
                not own_gate
                and item["id"] in verified
                and item["execution"].get("runner") == "factory-check"
            ):
                continue
            checks.append(dict(item))
    if verified:
        for check in checks:
            if "after" in check:
                check["after"] = [dep for dep in check["after"] if dep not in verified]
    return checks, applicability


def normalize(check: dict[str, Any]) -> dict[str, Any]:
    execution = validate_execution({"cwd": ".", "timeout_seconds": 600, **check["execution"]})
    relative(execution["cwd"])
    for path in execution.get("inputs", []):
        relative(path)
    require(not execution.get("outputs"), "Review commands must not declare candidate outputs")
    require(execution.get("mode") != "update", "Review commands must preserve the candidate")
    return {**check, "execution": execution}


def active_commands(manifest: Mapping[str, Any], profile: ProjectData) -> list[dict[str, Any]]:
    selected, _ = selected_commands(manifest, profile)
    try:
        extra = ADDITIONAL_CHECKS.validate_python(manifest.get("additional_checks", []))
    except ValidationError as exc:
        raise ValueError(
            validation_message("Invalid additional_checks", exc, ADDITIONAL_CHECKS)
        ) from None
    by_id = {check["id"]: normalize(check) for check in selected}
    ids = {check["id"] for check in extra}
    require(len(ids) == len(extra), "duplicate additional Review check")
    require(
        ids.isdisjoint(check["id"] for check in review_followup_commands(profile)),
        "additional checks cannot reuse a registered Review follow-up ID",
    )
    for raw in extra:
        check = normalize(dict(raw))
        key = check["id"]
        original = by_id.get(key)
        if original is None:
            by_id[key] = check
            continue
        old, new = original["execution"], check["execution"]
        require(
            check["method"] == original["method"]
            and check.get("kind") == original["kind"]
            and check.get("after", original.get("after", [])) == original.get("after", [])
            and {k: v for k, v in old.items() if k != "inputs"}
            == {k: v for k, v in new.items() if k != "inputs"}
            and set(old.get("inputs", [])) <= set(new.get("inputs", [])),
            "additional check changes registered Review command: " + key,
        )
        by_id[key] = {**original, "execution": new}
    return list(by_id.values())


def _dependencies(
    check_id: str, checks: dict[str, dict[str, Any]], owners: dict[str, str]
) -> list[str]:
    check = checks[check_id]
    children = check["execution"].get("stages", [])
    result: list[str] = []
    completed = set()
    for stage in [check_id, *children]:
        for dep in checks[stage].get("after", []):
            require(dep in checks, "inactive/unknown review dependency: " + dep)
            owner = owners.get(dep, dep)
            if owner == check_id:
                require(dep in completed, "composite stage dependency is out of order: " + dep)
            elif owner not in result:
                result.append(owner)
        completed.add(stage)
    return result


def ordered_commands(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {check["id"]: normalize(check) for check in checks}
    require(len(by_id) == len(checks), "duplicate review check")
    owners: dict[str, str] = {}
    for check_id, check in by_id.items():
        for child in check["execution"].get("stages", []):
            require(
                child != check_id and child in by_id and child not in owners,
                "composite stages require distinct active command declarations",
            )
            require(
                not by_id[child]["execution"].get("stages"),
                "composite stage must be a direct command",
            )
            owners[child] = check_id
    dependencies = {
        check_id: _dependencies(check_id, by_id, owners)
        for check_id in by_id
        if check_id not in owners
    }
    try:
        order = list(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise ValueError("Project policy: review dependency cycle") from exc
    return [
        {**by_id[key], "after": dependencies[key]} if dependencies[key] else by_id[key]
        for key in order
    ]


def registered_check(manifest: Mapping[str, Any], tool_id: str) -> dict[str, Any]:
    for category in ("checks", "followup_checks"):
        for check in manifest.get(category, []):
            if check["id"] == tool_id:
                return dict(check)
    raise ValueError("Unknown review check: " + tool_id)


def stages_for(manifest: Mapping[str, Any], tool_id: str) -> list[dict[str, Any]]:
    tool = registered_check(manifest, tool_id)
    if not (children := tool["execution"].get("stages")):
        expected = manifest.get("followup_test", {}).get(tool_id)
        return [{**tool, "followup_test": expected}] if expected else [tool]
    profile = validate_snapshot(manifest["project_policy"])
    by_id = {item["id"]: item for item in active_commands(manifest, profile)}
    return [by_id[child] for child in children]


def command_inputs(manifest: Mapping[str, Any], tool_id: str) -> list[str]:
    parent = registered_check(manifest, tool_id)
    return sorted(
        {
            path
            for spec in [parent, *stages_for(manifest, tool_id)]
            for path in spec["execution"].get("inputs", [])
        }
    )


def plan_hash(manifest: Mapping[str, Any], tool_id: str) -> str:
    tool = registered_check(manifest, tool_id)
    return graph_identity(
        [manifest["project_policy"]["sha256"], tool, stages_for(manifest, tool_id)]
    )


def requires_selection(spec: Mapping[str, Any]) -> bool:
    return spec.get("kind") == "tests" or bool(spec["execution"].get("selection_files"))


def mode_for(spec: Mapping[str, Any]) -> Literal["full", "filtered"]:
    return "filtered" if spec["execution"].get("mode") == "filtered" else "full"


def test_id_matches(case: str, expected: str) -> bool:
    return case == expected or (
        "[" not in expected and case.startswith(expected + "[") and case.endswith("]")
    )


def selection_error(
    spec: dict[str, Any],
    selection: CheckSelection | None,
    scope: dict[str, str] | None = None,
    observations: list[ReportedStage] | None = None,
) -> str | None:
    if scope is None:
        scope = {
            path: "observed"
            for path in (selection.get("files", []) if selection is not None else [])
        }
    reported = [row["observation"] for row in observations or [] if row["observation"] is not None]
    error = verification.selection_error(cast(ExecutableCheck, spec), selection, scope, reported)
    if error:
        return error
    assert selection is not None
    if selection["mode"] == "full" and selection.get("skipped"):
        return (
            "Missing valid full test selection/completion evidence: inconsistent selected, "
            "completed or skipped counts"
        )
    if expected := spec.get("followup_test"):
        completed = selection.get("tests", [])
        skipped = selection.get("skipped_tests", [])
        if (
            len(completed) != selection["completed"]
            or len(skipped) != selection.get("skipped", 0)
            or len(set(completed + skipped)) != selection["selected"]
            or not all(test_id_matches(case, expected) for case in completed + skipped)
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


def _audited_selection_error(
    stage: CheckStageResult, spec: dict[str, Any], scope_files: list[str]
) -> str | None:
    if stage["status"] not in {"PASS", "FAIL"} or not requires_selection(spec):
        return None
    # Live inputs are sealed in the receipt input hash. Audit checks their names
    # and the frozen selector without reopening them.
    scope = {path: "sealed" for path in [*scope_files, *spec["execution"].get("inputs", [])]}
    if error := selection_error(spec, stage["selection"], scope, stage["observations"]):
        return error
    return test_failure_error(spec, stage["observations"]) if stage["status"] == "FAIL" else None


def _audit_stage(
    stage: CheckStageResult,
    spec: dict[str, Any],
    attempt_id: str,
    commands: list[dict[str, Any]],
    scope_files: list[str],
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
    if status == "PASS":
        if command["exit_code"] != 0 or command.get("error") or stage["reason"]:
            return "successful stage contradicts its command"
        if stage["launched"] is not True and not stage.get("reused_from"):
            return "successful stage requires an observed execution"
    elif status == "FAIL":
        if command["exit_code"] in (0, None) or command.get("error") or not stage["reason"]:
            return "failed stage contradicts its command"
    elif not stage["reason"]:
        return "blocked stage lacks its reason"
    if error := _audited_selection_error(stage, spec, scope_files):
        return error
    if status in {"PASS", "FAIL"} and set(stage["log_hashes"]) != {"stdout_path", "stderr_path"}:
        return "observed command lacks retained log identity"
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
    observed = stage["observations"]
    if expected_ids := (
        stage.get("provenance", {}).get("stages", [])
        if expected.get("runner") == "factory-check" and status in {"PASS", "FAIL"}
        else reported_ids(spec)
    ):
        if [item["id"] for item in observed] != expected_ids:
            return "missing expected reported stage"
        if status == "PASS" and any(
            item["status"] != "PASS" or item["observation"] is None for item in observed
        ):
            return "successful aggregate lacks successful reported stages"
    if any(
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
    specs = stages_for(manifest, tool_id)
    if result.get("plan_hash") != plan_hash(manifest, tool_id) or len(stages) != len(specs):
        return ["stage receipts differ from pinned plan"]
    commands = result["commands"]
    errors = [
        f"{stage['id']}: {error}"
        for stage, spec in zip(stages, specs, strict=True)
        if (error := _audit_stage(stage, spec, attempt_id, commands, manifest["scope_files"]))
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
                and any(test_id_matches(case, scenario) for case in selection.get("tests", []))
            )
    return False
