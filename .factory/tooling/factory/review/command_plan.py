"""Select and verify commands for a pinned final Review snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import ConfigDict, TypeAdapter, ValidationError

from factory.checks.command import validate_execution
from factory.decisions.decision_contract import validate_answers
from factory.project.contracts import ProjectData
from factory.project.profile_io import validate_snapshot
from factory.project.profile_rules import matches, relative, require, review_followup_commands
from factory.review.check_receipt_contract import CheckSelection, CheckStageResult
from factory.review.protocol.shapes import AdditionalCheck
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
            checks.append(dict(item))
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
        return [tool]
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


def selection_error(spec: Mapping[str, Any], selection: CheckSelection | None) -> str | None:
    if selection is None:
        return "Missing actual test selection and completion evidence"
    if selection["selected"] == 0 or selection["completed"] == 0:
        return "Zero executed tests"
    skipped = selection.get("skipped", 0)
    if (
        selection["mode"] != mode_for(spec)
        or selection["selected"] != selection["completed"] + skipped
        or (mode_for(spec) == "full" and skipped)
        or (spec["execution"].get("selection_files") and not selection.get("files"))
        or len(set(selection.get("files", []))) != len(selection.get("files", []))
        or len(set(selection.get("tests", []))) != len(selection.get("tests", []))
        or len(selection.get("tests", [])) > selection["completed"]
    ):
        return "Test selection differs from the required mode or completion"
    return None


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


def _audit_stage(
    stage: CheckStageResult, spec: dict[str, Any], attempt_id: str, commands: list[dict[str, Any]]
) -> str | None:
    index = stage["command_index"]
    status = stage["status"]
    expected = spec["execution"]
    stage_id = stage_execution_id(attempt_id, spec["id"])
    if (stage["id"], stage["execution_id"]) != (spec["id"], stage_id):
        return "stage differs from the pinned attempt"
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
        if requires_selection(spec) and (error := selection_error(spec, stage["selection"])):
            return error
    elif status == "FAIL":
        if command["exit_code"] in (0, None) or command.get("error") or not stage["reason"]:
            return "failed stage contradicts its command"
    elif not stage["reason"]:
        return "blocked stage lacks its reason"
    if status in {"PASS", "FAIL"} and set(stage["log_hashes"]) != {"stdout_path", "stderr_path"}:
        return "observed command lacks retained log identity"
    observed = stage["observations"]
    if expected_ids := reported_ids(spec):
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
        if (error := _audit_stage(stage, spec, attempt_id, commands))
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
            return bool(selection and scenario in selection.get("tests", []))
    return False
