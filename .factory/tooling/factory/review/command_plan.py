"""Resolve the registered command plan for a pinned final Review snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import ConfigDict, TypeAdapter, ValidationError

from factory.checks.command import matches_execution, validate_execution
from factory.checks.ordering import command_dependencies
from factory.decisions.decision_contract import validate_answers
from factory.project.contracts import ProjectData
from factory.project.profile_io import validate_snapshot
from factory.project.profile_rules import (
    matches,
    project_checks,
    relative,
    require,
    required_checks,
    review_followup_commands,
    trusted_local_checks,
)
from factory.review.protocol.shapes import AdditionalCheck
from factory.runtime.workflow_core import graph_identity
from factory.validation import validation_message

Applicability = Literal["required", "excluded", "unresolved"]
ADDITIONAL_CHECKS = TypeAdapter[list[AdditionalCheck]](
    list[AdditionalCheck], config=ConfigDict(strict=True)
)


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
    # Implement forwards its slice checks to final Review as additional checks.
    # Resolve capabilities from the frozen profile, never from the request.
    defaults = trusted_local_checks(profile)
    implemented = project_checks(profile, all_processes=False)
    forwarded = {
        item["id"]: item
        for item in implemented
        if item["kind"] != "observation"
        and ("sandbox" in item["execution"] or item["id"] in defaults)
        and item["id"] in ids
        and item["id"] not in by_id
    }
    if forwarded:
        local = manifest.get("local_snapshot")
        task = {
            "scope": list(local["observed"]) if local else manifest["scope_files"],
            "policy_decisions": manifest.get("policy_decisions", {}),
        }
        # A slice can depend on a final command already selected or verified by the engine.
        verified = set(manifest.get("implement_verified_checks", []))
        included = by_id.keys() | ids | verified
        final = any(item["level"] == "final" and item["id"] in included for item in implemented)
        applicable = {item["id"] for item in required_checks(profile, task, final=final)}
        require(forwarded.keys() <= applicable, "Inapplicable registered Implement check")
        for key, item in forwarded.items():
            registered = normalize(dict(item))
            if "after" in registered:
                registered["after"] = [dep for dep in registered["after"] if dep not in verified]
            by_id[key] = registered
    for raw in extra:
        check = normalize(dict(raw))
        key = check["id"]
        original = by_id.get(key)
        if original is None:
            require(key not in defaults, "Inapplicable registered Review check: " + key)
            require(
                "sandbox" not in check["execution"], "Sandbox options require a registered check"
            )
            by_id[key] = check
            continue
        old, new = original["execution"], check["execution"]
        require(
            check["method"] == original["method"]
            and check.get("kind") == original["kind"]
            and check.get("after", original.get("after", [])) == original.get("after", [])
            and matches_execution(old, new),
            "additional check changes registered Review command: " + key,
        )
        by_id[key] = {**original, "execution": new}
    return list(by_id.values())


def ordered_commands(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {check["id"]: normalize(check) for check in checks}
    require(len(by_id) == len(checks), "duplicate review check")
    dependencies = command_dependencies(
        {key: check["execution"].get("stages", []) for key, check in by_id.items()},
        {key: check.get("after", []) for key, check in by_id.items()},
        test_modes={
            key: check["execution"].get("mode", "full")
            for key, check in by_id.items()
            if check.get("kind") == "tests"
        },
    )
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


@dataclass(frozen=True)
class CommandPlan:
    manifest: Mapping[str, Any]
    tool: dict[str, Any]
    stages: list[dict[str, Any]]

    def stage(self, stage_id: str) -> dict[str, Any]:
        for item in self.stages:
            if item["id"] == stage_id and item["execution"]["argv"]:
                return item
        raise ValueError("Physical stage outside the pinned check: " + stage_id)

    @property
    def inputs(self) -> list[str]:
        return sorted(
            {
                path
                for spec in [self.tool, *self.stages]
                for path in spec["execution"].get("inputs", [])
            }
        )

    @property
    def digest(self) -> str:
        return graph_identity([self.manifest["project_policy"]["sha256"], self.tool, self.stages])

    def sealed_scope(self) -> dict[str, str]:
        # The receipt pins contents in input_hash. Replaying it must not reopen the checkout.
        paths = set(self.manifest["scope_files"]) | set(self.inputs)
        # A changed path can be the deleted or former side of a rename.
        if local := self.manifest.get("local_snapshot"):
            paths.difference_update(
                path for path, sides in local["files"].items() if sides["new"] is None
            )
        if rows := self.manifest.get("selection"):
            paths -= {row["old"] for row in rows} - {row["new"] for row in rows}
        if files := self.manifest.get("source_sha256"):
            paths.difference_update(path for path, value in files.items() if value == "DELETED")
        return dict.fromkeys(paths, "sealed")


def resolve_command(manifest: Mapping[str, Any], tool_id: str) -> CommandPlan:
    tool = registered_check(manifest, tool_id)
    if children := tool["execution"].get("stages"):
        profile = validate_snapshot(manifest["project_policy"])
        by_id = {item["id"]: item for item in active_commands(manifest, profile)}
        stages = [by_id[child] for child in children]
    else:
        expected = manifest.get("followup_test", {}).get(tool_id)
        stages = [{**tool, "followup_test": expected}] if expected else [tool]
    return CommandPlan(manifest, tool, stages)
