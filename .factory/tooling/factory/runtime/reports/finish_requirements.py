"""Compute and apply the same evidence obligations at dispatch and handoff."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush

from factory.checks.contracts import CheckSpec
from factory.checks.ordering import command_dependencies
from factory.project.contracts import ProjectData
from factory.project.profile_rules import (
    boundary_gates,
    check_definition,
    project_checks,
    registered_check,
)
from factory.runtime.contracts import (
    CheckApprovalPolicy,
    CheckResult,
    ExecutionReceipt,
    GraphTopology,
    Node,
    Report,
    State,
    agent_key,
)
from factory.runtime.contracts import FinishRequirements as FinishRequirements
from factory.runtime.reports import acceptance
from factory.runtime.workflow_core import Invalid, acceptance_guard
from factory.tasks.contracts import Task


def supplemental_nodes(graph: GraphTopology) -> dict[str, Node]:
    """Identify focused nodes that need explicit authorization beyond the task plan."""
    return {
        node["id"]: node
        for node in graph["nodes"]
        if node["stage"] == "verify"
        and (task := graph["tasks"].get(node["task"])) is not None
        and set(node.get("required_check_ids", []))
        - {check["id"] for check in task["required_checks"]}
    }


@dataclass(frozen=True)
class PlannedCommand:
    priority: int
    after: tuple[str, ...]
    stages: tuple[str, ...]


def require_managed_checks(checks: Sequence[CheckSpec]) -> None:
    """Protected workers submit evidence but cannot launch a writer's generator."""
    for check in checks:
        if check["kind"] == "codegen" and check["execution"].get("outputs"):
            raise Invalid(
                f"CHECK_CAPABILITY_UNAVAILABLE: {check['id']} requires writer-owned codegen. "
                "Protected assignments cannot execute writer commands."
            )


def verification_check_ids(checks: Sequence[CheckSpec]) -> list[str]:
    """Read-only commands the engine can verify after the author's handoff."""
    return [
        check["id"]
        for check in checks
        if check["kind"] != "observation" and not check["execution"].get("outputs")
    ]


def requirements(
    profile: ProjectData,
    node: Node,
    task: Task,
    role: str | None,
    *,
    registered_only: bool = False,
) -> FinishRequirements:
    return _resolve(profile, node, task, role, registered_only=registered_only)[0]


def _resolve(
    profile: ProjectData,
    node: Node,
    task: Task,
    role: str | None,
    *,
    registered_only: bool,
) -> tuple[FinishRequirements, dict[str, PlannedCommand]]:
    stage = node["stage"]
    gates = boundary_gates(profile, "implement." + stage, task)
    all_checks = list(task["required_checks"])
    selected = node.get("required_check_ids")
    if selected is not None and role == "engine" and stage == "verify":
        declared = {check["id"] for check in all_checks}
        all_checks.extend(
            registered_check(profile, cid, task["scope"]) for cid in selected if cid not in declared
        )
        gates = [
            {**gate, "checks": [cid for cid in gate.get("checks", []) if cid in selected]}
            for gate in gates
        ]
    by_id = {c["id"]: c for c in all_checks}
    gated = {
        cid
        for gate in gates
        for cid in gate.get("checks", [])
        if role != "engine" or by_id[cid]["kind"] != "observation"
    }
    full = stage == "verify" and selected is None
    required = gated | (set(verification_check_ids(all_checks)) if full else set(selected or []))
    if selected is not None:
        acceptance.ensure(set(selected) <= set(by_id), "Unknown node required check")
    if role in {"judge", "verifier"}:
        required = {cid for cid in required if by_id[cid]["kind"] == "observation"}
        required.update(
            check["id"]
            for check in all_checks
            if check["kind"] == "observation" and check.get("assessor") == role
        )
    commands = "project-checks" in node.get("resources", [])
    if selected is not None:
        acceptance.ids(selected, "node required_check_ids", empty=True)
        acceptance.ensure(stage not in {"accept", "explore"}, "Node cannot select checks")
        acceptance.ensure(required <= set(by_id), "Unknown node required check")
    allowed = [
        check
        for check in all_checks
        if (selected is None or check["id"] in required)
        and (
            (
                check["kind"] == "observation"
                and role in {"judge", "verifier"}
                and check.get("assessor") == role
            )
            or (
                check["kind"] != "observation"
                and commands
                and (
                    (
                        role == "engine"
                        and check["kind"] != "codegen"
                        and not check["execution"].get("outputs")
                    )
                    or (
                        role in {"implementer", "doc-writer"}
                        and check["kind"] == "codegen"
                        and bool(check["execution"].get("outputs"))
                        and set(check["execution"]["outputs"]) <= set(node.get("owns", []))
                    )
                )
            )
        )
    ]
    for check in allowed:
        if role in {"implementer", "doc-writer"} and check["kind"] == "codegen":
            check_definition(registered_check(profile, check["id"], task["scope"]), check)
            acceptance.ensure(
                check["id"] in gated, "Code generation needs a registered producer boundary"
            )
    available = {check["id"] for check in allowed}
    acceptance.ensure(
        required <= available,
        "Required checks need project-checks reservation and exact output ownership",
    )
    approval_policies: dict[str, CheckApprovalPolicy] = {}
    for entry in project_checks(profile):
        if (
            role == "engine"
            and stage == "verify"
            and entry["id"] in available
            and (action := entry.get("approval_action"))
        ):
            approval_policies[entry["id"]] = {"action": action}
            if pattern := entry.get("approval_path_regex"):
                approval_policies[entry["id"]]["path_regex"] = pattern
        if entry["id"] in required:
            acceptance.ensure(
                set(entry.get("after", [])) <= available,
                "Missing registered prerequisites for check " + entry["id"],
            )
    plan = command_plan(profile, allowed, registered_only=registered_only)
    for cid in approval_policies:
        acceptance.ensure(
            cid not in plan or approval_policies.keys().isdisjoint(plan[cid].stages),
            f"Choose one approval policy for a composite or its stages: {cid}",
        )
    test_receipt = role == "engine" and full and task["risk"] == "high"
    if test_receipt:
        acceptance.ensure(
            any(check["kind"] == "tests" and check["id"] in required for check in allowed),
            "High-risk full verification requires a registered test command",
        )
    result: FinishRequirements = {
        "allowed_checks": allowed,
        "required_checks": [check for check in all_checks if check["id"] in required],
        "gates": gates,
        "evidence_kinds": [],
        "not_applicable_allowed": [],
        "require_test_receipt": test_receipt,
        "require_approval": stage == "review" and role != "verifier",
        "require_writes_ready": role == "implementer"
        and bool(node.get("owns"))
        and not any(check["kind"] == "codegen" for check in allowed),
        "require_evidence": stage == "verify",
    }
    if approval_policies:
        result["approval_policies"] = approval_policies
    return result, plan


def deferred_checks(plan: Mapping[str, PlannedCommand], failed: str) -> set[str]:
    """The failed command, all its stages and downstream commands wait as a unit."""
    deferred = {failed}
    for key, command in plan.items():  # Prerequisites precede consumers.
        if key == failed or failed in command.stages or not deferred.isdisjoint(command.after):
            deferred.add(key)
            deferred.update(command.stages)
    return deferred


def independent_approval_checks(
    profile: ProjectData, node: Node, task: Task, check_id: str
) -> set[str]:
    """Derive the approval evidence from the full task gate."""
    full = node.copy()
    full.pop("required_check_ids", None)
    obligations, plan = _resolve(profile, full, task, "engine", registered_only=True)
    deferred = deferred_checks(plan, check_id)
    return {check["id"] for check in obligations["required_checks"]} - deferred


def controlled_failures(state: State, node: Node) -> dict[str, ExecutionReceipt]:
    """Project-configured failures must wait for the owner approval path."""
    dispatch = state["nodes"][node["id"]]
    result = dispatch.get("engine_verification")
    if result is None or result["outcome"] != "FAIL" or dispatch["status"] != "blocked":
        return {}
    policies = {
        entry["id"]
        for entry in project_checks(state["config"]["_project"]["data"], all_processes=False)
        if entry.get("approval_action")
    }
    return {
        cid: record
        for cid, key in result["receipts"].items()
        if cid in policies and (record := state["executions"][key])["status"] == "FAIL"
    }


def command_plan(
    profile: ProjectData,
    checks: Sequence[CheckSpec],
    *,
    registered_only: bool = True,
) -> dict[str, PlannedCommand]:
    """Schedule roots by prerequisite, cost and declaration order. No retries or file reads."""
    commands = [c for c in checks if c["kind"] != "observation"]
    if not commands:
        return {}
    selected = {c["id"]: c for c in commands}
    acceptance.ensure(len(selected) == len(commands), "Duplicate Implement check")
    registered = {
        entry["id"]: entry for entry in project_checks(profile, all_processes=not registered_only)
    }
    stages = {key: c["execution"].get("stages", []) for key, c in selected.items()}
    dependencies = command_dependencies(
        stages,
        {key: entry.get("after", []) for key, entry in registered.items()},
        test_modes={
            key: check["execution"].get("mode", "full")
            for key, check in selected.items()
            if check["kind"] == "tests"
        },
    )
    for key, parts in stages.items():
        if registered_only:
            acceptance.ensure(key in registered, "Unregistered Implement command: " + key)
        if parts:
            acceptance.ensure(
                {key, *parts} <= registered.keys()
                and all(
                    selected[child]["execution"].get("mode") == "full"
                    and not selected[child]["execution"].get("outputs")
                    for child in parts
                ),
                "Composite requires registered, assigned direct read-only stages declared full",
            )

    def priority(key: str) -> int:
        if key in registered and registered[key]["level"] == "final":
            return 3
        command = selected[key]
        if command["kind"] == "static":
            return 0
        return 1 if command["execution"].get("mode") == "filtered" else 2

    order = {key: index for index, key in enumerate(dependencies)}
    sorter = TopologicalSorter(dependencies)
    try:
        sorter.prepare()
    except CycleError as exc:
        raise ValueError("Registered command dependency cycle") from exc
    ready: list[tuple[int, int, str]] = []
    plan: dict[str, PlannedCommand] = {}
    while sorter.is_active():
        for key in sorter.get_ready():
            heappush(ready, (priority(key), order[key], key))
        cost, _, key = heappop(ready)
        plan[key] = PlannedCommand(cost, tuple(dependencies[key]), tuple(stages[key]))
        sorter.done(key)
    return plan


def first_unassigned_check(
    obligations: FinishRequirements, checks: list[CheckResult]
) -> CheckResult | None:
    allowed = {check["id"] for check in obligations["allowed_checks"]}
    return next(
        (
            check
            for check in checks
            if not (
                (
                    check.get("category") == "additional"
                    and (check.get("kind") == "observation" or bool(obligations["evidence_kinds"]))
                )
                or check.get("id") in allowed
            )
        ),
        None,
    )


def validate_selection(obligations: FinishRequirements, checks: list[CheckResult]) -> None:
    check = first_unassigned_check(obligations, checks)
    if check is not None:
        raise ValueError(f"Check not assigned to this node: {check.get('id')}")


def observation_feedback(spec: CheckSpec, checks: list[CheckResult]) -> list[str]:
    """Explain a rejected observation using only assigned IDs and field names."""
    try:
        acceptance.verify_results([spec], checks)
    except ValueError:
        if not checks:
            return ["checks"]
        if len(checks) != 1:
            return ["id"]
        check = checks[0]
        actual: Mapping[str, object] = check
        expected: Mapping[str, object] = spec
        differences = [
            name
            for name in ("category", "kind", "assessor", "method")
            if actual.get(name) != expected.get(name)
        ]
        criteria = check.get("criteria")
        if (
            criteria is None
            or len(criteria) != len(set(criteria))
            or set(criteria) != set(spec["criteria"])
        ):
            differences.append("criteria")
        return differences or ["result or evidence"]
    return []


def validate_pass(obligations: FinishRequirements, report: Report) -> None:
    checks = report.get("checks", [])
    validate_selection(obligations, checks)
    required = obligations["required_checks"]
    required_ids = {check["id"] for check in required}
    acceptance.verify_results(
        required,
        [check for check in checks if check.get("id") in required_ids],
    )
    kinds = {c.get("kind") for c in checks if acceptance.successful(c)}
    reasons = report.get("not_applicable", {})
    acceptance.ensure(
        not obligations["evidence_kinds"]
        or set(reasons) <= set(obligations["not_applicable_allowed"]),
        "Not-applicable reason cannot replace assigned evidence",
    )
    for kind in obligations["evidence_kinds"]:
        if kind not in kinds:
            if kind not in obligations["not_applicable_allowed"]:
                raise ValueError(f"Missing {kind} receipt")
            reason = reasons.get(kind)
            if not (isinstance(reason, str) and reason.strip()):
                raise ValueError(f"Missing {kind} evidence or justified not_applicable reason")
    if obligations["require_test_receipt"]:
        acceptance.ensure(
            report.get("stage_result") != "WRITES_READY",
            "A required test receipt cannot be replaced by WRITES_READY",
        )
        test_ids = {c["id"] for c in obligations["allowed_checks"] if c["kind"] == "tests"}
        acceptance.ensure(
            any(c.get("id") in test_ids and acceptance.successful(c) for c in checks),
            "Missing required successful tests receipt",
        )
    if obligations["require_writes_ready"]:
        acceptance.ensure(
            report.get("stage_result") == "WRITES_READY",
            "Unlocked writer returns WRITES_READY, checks deferred",
        )
    if obligations["require_evidence"]:
        acceptance.ensure(checks, "Missing verification evidence")
    if obligations["require_approval"]:
        acceptance.ensure(report.get("verdict") == "APPROVE", "Missing independent APPROVE")


def for_node(state: State, node: Node, *, engine: bool = False) -> FinishRequirements:
    return plan_for_node(state, node, engine=engine)[0]


def plan_for_node(
    state: State, node: Node, *, engine: bool = False
) -> tuple[FinishRequirements, dict[str, PlannedCommand]]:
    engine = engine or (node["stage"] == "verify" and node["agent"] is None)
    return acceptance_guard(
        _resolve,
        state["config"]["_project"]["data"],
        node,
        state["graph"]["tasks"][node["task"]],
        "engine" if engine else state["graph"]["agents"][agent_key(node)]["role"],
        registered_only=engine or "source" in state["config"],
    )
