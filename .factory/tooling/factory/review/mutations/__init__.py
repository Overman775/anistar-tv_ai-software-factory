"""Coordinate snapshot-bound mutation evidence inside a Review process transaction."""

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, cast

from pydantic import Field, TypeAdapter

from factory.decisions.decision_contract import PredicateDefinition, validate_answer
from factory.graphs.program import Operations
from factory.processes import routing
from factory.processes.records import Attempt, ProcessRun
from factory.review import decisions, reviewer_jobs
from factory.review.check_receipts import (
    observed_status,
    reported_error,
    reported_ids,
    scenario_is_covered,
)
from factory.review.command_plan import CommandPlan, resolve_command
from factory.review.materials import CandidateMaterial
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.evidence import validate_tool_results
from factory.review.receipt_view import mutation_attempt
from factory.runtime.commands.verification import is_filtered_make
from factory.runtime.workflow_core import digest, graph_identity, require

from .contracts import (
    AuthorRecovery,
    AuthorRequirements,
    Bind,
    Claim,
    CommandReceipt,
    CommandRef,
    Disposition,
    Missing,
    MutationReceipt,
    MutationScenario,
    Patches,
    Preparation,
    Result,
    Review,
    ScenarioDecision,
    SessionBinding,
)

PREDICATE: PredicateDefinition = {
    "id": "review-needs-mutation",
    "type": "predicate",
    "question": (
        "Would reproducing this specific fault resolve an open question about the "
        "existing tests' ability to detect it?"
    ),
    "criteria": {
        "true": (
            "The expected behavior and plausible fault are known. Existing evidence leaves "
            "test sensitivity open. Identify the trigger, fault and observable activation."
        ),
        "false": (
            "Cite sufficient evidence, a demonstrated coverage gap, or a specific alternative "
            "check. An executed test can suffice when it reaches the actual behavior and an "
            "independent assertion would catch this exact fault."
        ),
    },
}

type Boundary = Literal["author", "wait", "execute", "reconcile", "review", "settled"]
TYPE_SUBMIT = TypeAdapter(
    Annotated[Bind | Patches | AuthorRecovery | Review, Field(discriminator="action")]
)
TYPE_RECORD = TypeAdapter(Annotated[Claim | Missing | Result, Field(discriminator="action")])
KEY = "mutations"
RISK_ORDER = ("critical", "high", "medium", "low")
ACTIVE = {"reserved", "running", "unknown"}


def operations() -> Operations:
    names: tuple[Boundary, ...] = ("author", "wait", "execute", "reconcile", "review", "settled")

    def at(expected: Boundary) -> Callable[[ProcessRun], bool]:
        return lambda run: mutation_boundary(run) == expected

    actions = {
        f"mutation_{boundary}": routing.offer(
            f"mutation-{boundary}",
            {"author": "implementer", "review": "reviewer"}.get(boundary),
        )
        for boundary in names
    }
    return Operations(
        actions,
        {"mutation_boundary": {name: at(name) for name in names}},
        routing.reject,
        inputs=dict.fromkeys([*actions, "mutation_boundary"], ProcessRun),
    )


def mutation_boundary(run: ProcessRun) -> Boundary:
    state = run.state.facts.get(KEY)
    if not state or not state["approved"]:
        return "settled"
    author = state["author"]
    if author["status"] == "reserved":
        return "author"
    if author["status"] in {"running", "unknown"}:
        return "wait"
    if any(_ready(state, scenario_id) for scenario_id in state["approved"]):
        return "execute"
    if any(
        (attempt := _latest(state, key)) and attempt["status"] in {"running", "missing"}
        for key in state["approved"]
    ):
        return "reconcile"
    if set(state["approved"]) - state["conclusions"].keys():
        return "review"
    return "settled"


def active(run: ProcessRun) -> bool:
    return mutation_boundary(run) != "settled"


def has_unsettled_execution(run: ProcessRun) -> bool:
    state = run.state.facts.get(KEY, {})
    return any(
        attempt["status"] in {"running", "missing"}
        for attempts in state.get("attempts", {}).values()
        for attempt in attempts
    )


def _main(run: ProcessRun) -> Attempt | None:
    return next(
        (
            attempt
            for attempt in reversed(run.state.attempts.get(reviewer_jobs.MAIN, []))
            if attempt.status == "done" and attempt.handle
        ),
        None,
    )


def _check_snapshot(run: ProcessRun, manifest: dict[str, Any]) -> str:
    decisions.require_manifest(run, manifest)
    local = manifest.get("local_snapshot")
    require(
        manifest.get("snapshot_id")
        and run.subject.get("workspace")
        and (
            local is None
            or local["id"] == manifest["snapshot_id"]
            and local["workspace"] == run.subject["workspace"]
        ),
        "Mutation testing needs the pinned Review workspace and snapshot",
    )
    return cast(str, manifest["snapshot_id"])


type MutationPlan = dict[tuple[str, str], CommandPlan]


def command_plan(manifest: dict[str, Any], scenario: MutationScenario) -> MutationPlan:
    # Keep the pinned stage order, including the necessary prefix of a composite.
    selected: dict[str, set[str]] = {}
    for command in [scenario.activation, *scenario.tests]:
        selected.setdefault(command.tool_id, set()).add(command.stage_id)

    by_id = {spec["id"]: spec for spec in manifest["checks"]}
    require(
        selected.keys() <= by_id.keys(), "Mutation requires a command from the pinned Review plan"
    )
    pending = [dep for tool in selected for dep in by_id[tool].get("after", [])]
    prerequisites: set[str] = set()
    while pending:
        dep = pending.pop()
        if dep not in prerequisites:
            prerequisites.add(dep)
            pending.extend(by_id[dep].get("after", []))
    planned: MutationPlan = {}
    for tool_id in by_id:
        if tool_id not in selected and tool_id not in prerequisites:
            continue
        resolved = resolve_command(manifest, tool_id)
        for spec in resolved.stages:
            planned[tool_id, spec["id"]] = resolved
            if tool_id not in prerequisites:
                selected[tool_id].discard(spec["id"])
                if not selected[tool_id]:
                    break
    require(
        all(
            (ref.tool_id, ref.stage_id) in planned for ref in [scenario.activation, *scenario.tests]
        ),
        "Physical stage outside the pinned check",
    )
    return planned


def require_mutation_runner(spec: dict[str, Any]) -> None:
    execution = spec["execution"]
    require("sandbox" not in execution, "Mutation runner cannot reproduce a project sandbox")
    require(
        execution.get("runner") != "factory-check" and not is_filtered_make(execution),
        f"Mutation stage {spec['id']} requires a verified checker report unavailable in disposable copies",
    )


def _direct(scenario: MutationScenario, disposition: Disposition, checks: dict[str, Any]) -> bool:
    evidence = disposition.evidence
    return bool(
        evidence
        and evidence.exercises_target
        and evidence.independent_expectation
        and not evidence.mocked_target
        and evidence.expected == scenario.expected
        and evidence.expectation_source == scenario.expectation_source
        and any(
            (test.tool_id, test.stage_id, test.test, test.assertion)
            == (evidence.tool_id, evidence.stage_id, evidence.test, evidence.exact_assertion)
            and (scenario.required_level is None or test.level == scenario.required_level)
            for test in scenario.tests
        )
        and scenario_is_covered(checks.get(evidence.tool_id, {}), evidence.stage_id, evidence.test)
    )


def _decision(
    scenario: MutationScenario, value: ScenarioDecision, checks: dict[str, Any]
) -> dict[str, Any]:
    require((value.answer is None) != (value.unresolved is None), "Supply one predicate outcome")
    decision: dict[str, Any] = {
        "submission": value.model_dump(mode="json"),
        "result": None,
        "status": "open",
        "reason": value.unresolved["reason"] if value.unresolved else "",
    }
    if value.answer is None:
        require(value.disposition is None, "An unresolved predicate cannot close a scenario")
        return decision
    try:
        result = validate_answer(PREDICATE, value.answer)
    except ValueError as exc:
        require(value.disposition is None, "An unresolved predicate cannot close a scenario")
        decision["reason"] = str(exc)
        return decision

    decision["result"] = result
    disposition = value.disposition
    if result["value"] is True:
        require(disposition is None, "An approved mutant takes no skip disposition")
        return {**decision, "status": "approved", "reason": result["reason"]}
    require(disposition is not None, "A false predicate needs a scoped disposition")
    assert disposition is not None
    # An agent can propose that a test is sufficient. Its actual executed identity,
    # independent expected value and unmocked target must also be established.
    if disposition.kind == "direct":
        sufficient = _direct(scenario, disposition, checks)
        return {
            **decision,
            "status": "sufficient" if sufficient else "open",
            "reason": disposition.reason
            if sufficient
            else "Direct evidence does not establish this exact fault",
        }
    if disposition.kind == "coverage_gap" and not disposition.primary_evidence:
        return {**decision, "reason": "Coverage gap awaits pinned primary evidence"}
    return {**decision, "status": disposition.kind, "reason": disposition.reason}


def _session_busy(run: ProcessRun, handle: str, dispatch: str) -> bool:
    return any(
        attempt.status in ACTIVE and attempt.handle == handle and attempt.dispatch != dispatch
        for attempts in run.state.attempts.values()
        for attempt in attempts
    )


def _session_problem(
    run: ProcessRun,
    session: SessionBinding | None,
    required: AuthorRequirements,
    snapshot_id: str,
    dispatch: str,
) -> str | None:
    if session is None:
        return "No known author session"
    if session.busy or _session_busy(run, session.handle, dispatch):
        return "Author session already has an active assignment"
    if session.role != "implementer":
        return "Author session role differs from Implementer"
    if session.snapshot_id != snapshot_id:
        return "Author session belongs to a different candidate snapshot"
    if (session.profile, session.instructions, session.context) != (
        required.profile,
        required.instructions,
        required.context,
    ):
        return "Author session profile, instructions or context is incompatible"
    main = _main(run)
    if main is not None and session.handle == main.handle:
        return "Implementer must use a separate session from the main Reviewer"
    return None


def _check_scenario(
    manifest: dict[str, Any],
    scenario: MutationScenario,
    protected: set[str],
) -> None:
    require(
        scenario.requirement_id in decisions.criterion_ids(manifest), "Unknown mutation requirement"
    )
    require(
        scenario.expected != scenario.activated,
        "Mutation witness must distinguish the two outcomes",
    )
    require(
        len(set(scenario.paths)) == len(scenario.paths)
        and all(
            valid_scope_path(path)
            and path != "."
            and "\\" not in path
            and not any(p in {".git", ".factory"} for p in PurePosixPath(path).parts)
            for path in scenario.paths
        ),
        "Mutation needs unique authorized product paths",
    )
    require(
        not set(scenario.paths) & protected,
        "Mutation patch cannot modify a registered check program or executed test file",
    )
    identities = {(test.tool_id, test.stage_id, test.test) for test in scenario.tests}
    require(len(identities) == len(scenario.tests), "Duplicate mutation test")
    plan = command_plan(manifest, scenario)
    for test in scenario.tests:
        stage = plan[test.tool_id, test.stage_id].stage(test.stage_id)
        require(stage.get("kind") == "tests", "Mutation test must use a registered test stage")


def _protected_paths(root: Path, manifest: dict[str, Any], checks: dict[str, Any]) -> set[str]:
    declared = set()
    for check in manifest["checks"]:
        for stage in resolve_command(manifest, check["id"]).stages:
            execution = stage["execution"]
            for argument in execution["argv"]:
                path = Path(argument)
                if not path.is_absolute():
                    declared.add((PurePosixPath(execution["cwd"]) / argument).as_posix())
                elif path.is_relative_to(root):
                    declared.add(path.relative_to(root).as_posix())
    observed = {
        path
        for check in checks.values()
        for stage in check["stages"]
        for path in (stage["selection"] or {}).get("files", [])
    }
    return declared | observed


def prepare(run: ProcessRun, manifest: dict[str, Any], value: object) -> dict[str, Any]:
    snapshot_id = _check_snapshot(run, manifest)
    proposal = Preparation.model_validate(value)
    require(
        proposal.snapshot_id == snapshot_id, "Mutation scenarios belong to a different snapshot"
    )
    if existing := run.state.facts.get(KEY):
        require(
            existing["preparation"] == proposal.model_dump(mode="json"),
            "Mutation batch is already pinned",
        )
        return status(run, manifest)
    main = _main(run)
    require(main is not None, "Mutation scenarios require the accepted main Reviewer session")
    assert main is not None

    route = decisions.decision_route(run)
    require(route["depth"] in {"medium", "high"}, "Mutation testing requires medium or high Review")
    checks = {key: group[-1] for key, group in run.state.facts.get("checks", {}).items() if group}
    require(
        not run.state.facts.get("executing")
        and all(checks.get(check["id"], {}).get("status") == "PASS" for check in manifest["checks"])
        and not validate_tool_results(list(checks.values()), manifest)[2],
        "Mutation testing requires current successful command receipts",
    )
    scenario_ids = {scenario.id for scenario in proposal.scenarios}
    require(
        len(scenario_ids) == len(proposal.scenarios) and scenario_ids == proposal.decisions.keys(),
        "Each unique scenario needs one predicate outcome",
    )
    evaluated = {}
    protected = _protected_paths(Path(run.subject["workspace"]), manifest, checks)
    scenarios = sorted(proposal.scenarios, key=lambda item: RISK_ORDER.index(item.risk))
    if "rules_policy" in run.subject:
        material = CandidateMaterial(run, Path(run.subject["workspace"]))
        require(
            all(material.permits(path, "new") for scenario in scenarios for path in scenario.paths),
            "Mutation scenario uses a path outside permitted Review material",
        )
    for scenario in scenarios:
        _check_scenario(manifest, scenario, protected)
        submission = proposal.decisions[scenario.id]
        if submission.disposition and submission.disposition.primary_evidence:
            decisions.check_evidence(run, manifest, submission.disposition.primary_evidence)
        evaluated[scenario.id] = _decision(scenario, submission, checks)
    approved = [key for key, outcome in evaluated.items() if outcome["status"] == "approved"]
    batch_id = graph_identity(
        [run.run_id, snapshot_id, [s.model_dump(mode="json") for s in scenarios], approved]
    )
    dispatch = graph_identity([batch_id, "implementer"])
    required = AuthorRequirements.model_validate(
        run.subject.get(
            "mutation_author_requirements",
            {
                "profile": "implementer",
                "instructions": graph_identity(run.handlers),
                "context": graph_identity(manifest["context"]),
            },
        )
    )
    problem = _session_problem(run, proposal.author, required, snapshot_id, dispatch)
    state = {
        "snapshot_id": snapshot_id,
        "preparation": proposal.model_dump(mode="json"),
        "batch_id": batch_id,
        "scenarios": {s.id: s.model_dump(mode="json") for s in scenarios},
        "approved": approved,
        "decisions": evaluated,
        "author": {
            "dispatch": dispatch,
            "status": "reserved" if approved else "not-needed",
            "mode": "new" if problem else "reuse",
            "reason": problem or "Free compatible session on the exact final candidate",
            "preferred_handle": proposal.author.handle if proposal.author and not problem else None,
            "excluded_handle": proposal.author.handle if proposal.author and problem else None,
            "requirements": required.model_dump(mode="json"),
            "session": None,
            "submissions": [],
            "observations": [],
            "missing": {},
        },
        "reviewer": {"dispatch": main.dispatch, "handle": main.handle},
        "patches": {},
        "attempts": {},
        "conclusions": {},
    }
    run.state.facts[KEY] = state
    if approved:
        node = _author_node(batch_id)
        run.state.attempts[node] = [
            Attempt(node=node, role="implementer", dispatch=dispatch, number=1)
        ]
    return status(run, manifest)


def _author_node(batch_id: str) -> str:
    return "mutation-author:" + batch_id


def _state(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    _check_snapshot(run, manifest)
    require(KEY in run.state.facts, "Prepare the mutation batch first")
    return cast(dict[str, Any], run.state.facts[KEY])


def _latest(state: dict[str, Any], key: str) -> dict[str, Any] | None:
    attempts = state["attempts"].get(key, [])
    return cast(dict[str, Any], attempts[-1]) if attempts else None


def _ready(state: dict[str, Any], key: str) -> bool:
    attempt = _latest(state, key)
    return key in state["patches"] and (attempt is None or attempt["status"] == "stopped")


def _attempt_outcome(scenario: MutationScenario, receipt: MutationReceipt) -> tuple[str, str]:
    if any(item.status == "FAIL" for item in receipt.baseline):
        return "base_unstable", "The equivalent baseline test did not pass"
    if receipt.error:
        return "open", receipt.error
    for lane, items in (("baseline", receipt.baseline), ("mutant", receipt.mutant)):
        for entry in items:
            if reason := lane_stop(lane, entry, scenario):
                return "open", reason
    for test in scenario.tests:
        if not any(
            (item.tool_id, item.stage_id) == (test.tool_id, test.stage_id)
            and item.status == "PASS"
            and _selected(item, test.test)
            for item in receipt.baseline
        ):
            return "open", "The exact test was not observed on the baseline"
    base = next((item.activation for item in receipt.baseline if item.activation), None)
    observed = next((item.activation for item in receipt.mutant if item.activation), None)
    if base is None or base.observed != scenario.expected:
        return "open", "Baseline activation witness did not establish the expected value"
    if observed is None or observed.observed != scenario.activated:
        value = observed.observed if observed else "missing"
        return (
            "open",
            f"Activation witness gave {value}; the prescribed fault requires {scenario.activated}",
        )

    stages = {(item.tool_id, item.stage_id): item for item in receipt.mutant}
    detected = set()
    for test in scenario.tests:
        item = stages.get((test.tool_id, test.stage_id))
        if item is None or not _selected(item, test.test):
            return "open", "The exact test was not observed on the mutant"
        if any(failure.test == test.test for failure in item.target_failures):
            detected.add(test.level)
    if not detected:
        return "survived", "The prescribed fault took effect and every applicable test passed"
    if scenario.required_level and scenario.required_level not in detected:
        return (
            "level_missing",
            f"Fault detected; {scenario.required_level} coverage is still required",
        )
    return "detected", "An executed test caught the fault on the target assertion"


def _selected(receipt: CommandReceipt, test: str) -> bool:
    return bool(receipt.selection and test in receipt.selection.get("tests", []))


def _raw_outcome(
    state: dict[str, Any], key: str, scenario: MutationScenario
) -> tuple[str, str, list[str]]:
    latest = _latest(state, key)
    if latest is not None and latest["status"] != "done":
        return "open", latest["reason"], [latest["id"]]
    receipts = [
        MutationReceipt.model_validate(attempt["result"])
        for attempt in state["attempts"].get(key, [])
        if attempt["status"] == "done"
    ]
    if not receipts:
        return (
            "open",
            state["author"]["missing"].get(key, "Awaiting an applied patch and test receipt"),
            [],
        )
    observed = [_attempt_outcome(scenario, receipt) for receipt in receipts]
    outcomes = {item[0] for item in observed}
    ids = [receipt.attempt_id for receipt in receipts]
    if "base_unstable" in outcomes:
        return "open", "The test was unstable on the checked baseline", ids
    if {"detected", "survived"} <= outcomes or {"level_missing", "survived"} <= outcomes:
        if len({receipt.conditions_sha256 for receipt in receipts}) != 1:
            return "open", "The contradictory executions used different command conditions", ids
        return "intermittent", "The same activated fault was detected in only some runs", ids
    outcome, reason = observed[-1]
    return outcome, reason, ids


def _scenario_status(state: dict[str, Any], key: str) -> dict[str, Any]:
    scenario = MutationScenario.model_validate(state["scenarios"][key])
    evaluation = state["decisions"][key]
    outcome, reason, ids = (
        _raw_outcome(state, key, scenario)
        if key in state["approved"]
        else (evaluation["status"], evaluation["reason"], [])
    )
    return {
        "scenario": scenario.model_dump(mode="json"),
        "decision": evaluation,
        "outcome": outcome,
        "reason": reason,
        "attempt_ids": ids,
        "attempts": [mutation_attempt(item) for item in state["attempts"].get(key, [])],
        "patch": state["patches"].get(key),
        "conclusion": state["conclusions"].get(key),
    }


def status(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    decisions.require_manifest(run, manifest)
    state = run.state.facts.get(KEY)
    if not state:
        return {
            "active": False,
            "boundary": "settled",
            "batch": None,
            "scenarios": {},
            "open": [],
            "defects": [],
            "informational": [],
        }
    batch_keys = ("batch_id", "snapshot_id", "approved", "author", "reviewer")
    rows = {key: _scenario_status(state, key) for key in state["scenarios"]}
    open_ids, defects, informational = [], [], []
    gaps = {"coverage_gap", "survived", "level_missing", "intermittent"}
    for key, row in rows.items():
        outcome, conclusion, scenario = row["outcome"], row["conclusion"], row["scenario"]
        confirmed_gap = outcome == "coverage_gap" or (
            outcome in gaps and conclusion and conclusion["outcome"] == "defect"
        )
        if confirmed_gap and scenario["scope"] == "preexisting":
            informational.append(key)
        elif confirmed_gap:
            defects.append(key)
        elif (
            scenario["required"]
            and outcome != "sufficient"
            and (not conclusion or conclusion["outcome"] != "sufficient")
        ):
            open_ids.append(key)
    boundary = mutation_boundary(run)
    return deepcopy(
        {
            "active": boundary != "settled",
            "boundary": boundary,
            "batch": {key: state[key] for key in batch_keys},
            "scenarios": rows,
            "open": open_ids,
            "defects": defects,
            "informational": informational,
            "ready": [key for key in state["approved"] if _ready(state, key)],
        }
    )


def _review(run: ProcessRun, state: dict[str, Any], value: Review) -> None:
    bound = state["reviewer"]
    require(value.handle == bound["handle"], "Continue the original main Reviewer session")
    require(
        not _session_busy(run, value.handle, bound["dispatch"]),
        "The main Reviewer session already has an active assignment",
    )
    require(
        state["author"]["status"] in {"done", "failed"}, "Mutation author handoff is still active"
    )
    require(
        value.conclusions.keys() <= set(state["approved"]), "Unknown approved mutation scenario"
    )
    for key, conclusion in value.conclusions.items():
        scenario = MutationScenario.model_validate(state["scenarios"][key])
        outcome, _, ids = _raw_outcome(state, key, scenario)
        require(
            ids == conclusion.attempt_ids, "Conclusion must bind the observed mutation attempts"
        )
        require(
            conclusion.outcome == "open"
            or conclusion.outcome == "sufficient"
            and outcome == "detected"
            or conclusion.outcome == "defect"
            and outcome in {"survived", "level_missing", "intermittent"},
            "Mutation conclusion is stronger than the physical evidence",
        )
        require(not _ready(state, key), "Complete the available execution first")
        require(
            not (current := _latest(state, key)) or current["status"] not in {"running", "missing"},
            "Reconcile the original execution first",
        )
        state["conclusions"][key] = conclusion.model_dump(mode="json")


def _offer_author(run: ProcessRun, state: dict[str, Any]) -> Attempt:
    require(bool(state["approved"]), "No approved mutation scenarios")
    return routing.active(run, _author_node(state["batch_id"]), state["author"]["dispatch"])


def author_packet(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    state = _state(run, manifest)
    attempt = _offer_author(run, state)
    require(
        run.state.terminal is None and attempt.status in {"reserved", "running"},
        "No active mutation author handoff",
    )
    return deepcopy(
        {
            "snapshot_id": state["snapshot_id"],
            "batch_id": state["batch_id"],
            "dispatch": attempt.dispatch,
            "author": state["author"],
            "scenarios": [state["scenarios"][key] for key in state["approved"]],
            "instruction": (
                "Prepare one plausible fault per scenario. Return a separate patch to the "
                "disposable candidate base with its path list and SHA-256. Preserve the "
                "existing tests and derive each expected result from the cited requirement "
                "or an independent example."
            ),
        }
    )


def _patches(state: dict[str, Any], value: Patches) -> None:
    pending = set(state["approved"])
    require(
        (value.patches.keys() | value.missing.keys()) <= pending
        and not (value.patches.keys() & value.missing.keys()),
        "Return one patch or concrete reason per approved scenario",
    )
    require(
        not value.usage or value.usage.session == value.handle,
        "Usage session differs from the author",
    )
    for key, patch in value.patches.items():
        allowed = set(state["scenarios"][key]["paths"])
        require(
            len(set(patch.paths)) == len(patch.paths)
            and set(patch.paths) <= allowed
            and digest(patch.diff.encode("utf-8")) == patch.sha256,
            "Patched paths or digest differ from the approved author handoff",
        )
        state["patches"][key] = patch.model_dump(mode="json")
    for key in pending - value.patches.keys():
        state["author"]["missing"][key] = value.missing.get(
            key, "No patch returned for the approved scenario"
        )


def submit(run: ProcessRun, manifest: dict[str, Any], value: object) -> dict[str, Any]:
    state = deepcopy(_state(run, manifest))
    data = TYPE_SUBMIT.validate_python(value)
    if isinstance(data, Review):
        _review(run, state, data)
    else:
        author = state["author"]
        attempt = _offer_author(run, state)
        require(data.dispatch == attempt.dispatch, "Wrong mutation author ticket")
        payload = data.model_dump(mode="json")
        if payload in author["submissions"]:
            return status(run, manifest)
        require(attempt.status in ACTIVE, "Mutation author ticket is already closed")
        if isinstance(data, Bind):
            problem = _session_problem(
                run,
                data.session,
                AuthorRequirements.model_validate(author["requirements"]),
                state["snapshot_id"],
                attempt.dispatch,
            )
            require(problem is None, problem or "Invalid author session")
            preferred = author["preferred_handle"]
            require(
                data.session.handle != author["excluded_handle"],
                "The incompatible author ticket requires a new session",
            )
            require(
                not preferred or data.session.handle == preferred,
                "Continue the pinned author session",
            )
            require(
                attempt.handle in {None, data.session.handle},
                "Author ticket already binds a different session",
            )
            author["session"] = data.session.model_dump(mode="json")
            attempt.handle, attempt.status = data.session.handle, "running"
        elif isinstance(data, Patches):
            require(
                attempt.handle == data.handle and attempt.status == "running",
                "Submit patches from the bound author session",
            )
            _patches(state, data)
            if data.usage is not None:
                attempt.evidence.append({"usage": data.usage.model_dump(mode="json")})
            attempt.status, attempt.outcome = "done", "patches"
        else:
            author["observations"].append({"action": data.action, "reason": data.reason})
            attempt.status = "unknown" if data.action == "author-lost" else "failed"
            if attempt.status == "failed":
                author["missing"] = {key: data.reason for key in state["approved"]}
        author["status"] = attempt.status
        author["submissions"].append(payload)
    run.state.facts[KEY] = state
    return status(run, manifest)


def _claim(run: ProcessRun, state: dict[str, Any], data: Claim) -> dict[str, Any]:
    key = data.scenario_id
    require(
        state["author"]["status"] == "done" and key in state["patches"],
        "No approved patch is ready",
    )
    attempts = state["attempts"].setdefault(key, [])
    attempt_id = graph_identity([run.run_id, state["batch_id"], key, data.request])
    prior = next((item for item in attempts if item["id"] == attempt_id), None)
    if prior is not None:
        require(
            prior["repeat_reason"] == data.repeat_reason,
            "Mutation execution request already binds different inputs",
        )
        return cast(dict[str, Any], prior)
    latest = _latest(state, key)
    require(
        _ready(state, key) or latest and latest["status"] == "done" and data.repeat_reason,
        "Reconcile the original attempt before starting a new mutation execution",
    )
    new = {
        "id": attempt_id,
        "request": data.request,
        "repeat_reason": data.repeat_reason,
        "status": "running",
        "reason": "No receipt for the original attempt",
        "result": None,
    }
    attempts.append(new)
    state["conclusions"].pop(key, None)
    return new


def execution_inputs(
    run: ProcessRun, manifest: dict[str, Any], scenario_id: str, attempt_id: str
) -> tuple[MutationScenario, dict[str, Any], dict[str, Any]]:
    state = _state(run, manifest)
    items = state["attempts"].get(scenario_id, [])
    attempt = next((item for item in items if item["id"] == attempt_id), None)
    require(
        attempt
        and (
            attempt["status"] == "done"
            or attempt is items[-1]
            and attempt["status"] in {"running", "missing"}
        ),
        "Mutation execution does not bind the original active attempt",
    )
    assert attempt is not None
    return (
        MutationScenario.model_validate(state["scenarios"][scenario_id]),
        deepcopy(state["patches"][scenario_id]),
        deepcopy(attempt),
    )


def lane_stop(lane: str, entry: CommandReceipt, scenario: MutationScenario) -> str | None:
    """Only a failure of the intended assertion may continue the mutant sequence."""
    if entry.status == "BLOCKED" or (entry.status == "FAIL" and lane == "baseline"):
        return "Mutation baseline or test execution failed to complete"
    if entry.status == "PASS":
        return "Passing command reported assertion failures" if entry.target_failures else None
    targets = {
        (test.test, test.assertion)
        for test in scenario.tests
        if (test.tool_id, test.stage_id) == (entry.tool_id, entry.stage_id)
        and _selected(entry, test.test)
    }
    if not entry.target_failures or any(
        (failure.test, failure.assertion) not in targets
        or (failure.expected, failure.observed) != (scenario.expected, scenario.activated)
        for failure in entry.target_failures
    ):
        return "Mutant command failed outside the registered target assertion"
    return None


def _validate_receipt(
    run: ProcessRun, manifest: dict[str, Any], state: dict[str, Any], receipt: MutationReceipt
) -> None:
    key = receipt.scenario_id
    scenario, patch, _ = execution_inputs(run, manifest, key, receipt.attempt_id)
    require(
        (
            receipt.review_id,
            receipt.snapshot_id,
            receipt.batch_id,
            receipt.finding_id,
            receipt.patch_sha256,
        )
        == (
            manifest["review_id"],
            state["snapshot_id"],
            state["batch_id"],
            scenario.finding_id,
            patch["sha256"],
        ),
        "Mutation receipt differs from its pinned scenario, patch or candidate",
    )
    require(
        receipt.applied_patch_sha256 in {None, patch["sha256"]}, "Applied mutation patch differs"
    )
    plan = command_plan(manifest, scenario)
    require(
        not receipt.mutant or len(receipt.baseline) == len(plan),
        "Mutant requires a complete baseline",
    )
    for lane, items in (("baseline", receipt.baseline), ("mutant", receipt.mutant)):
        require(
            len(items) <= len(plan)
            and [(item.tool_id, item.stage_id) for item in items] == list(plan)[: len(items)],
            "Mutation receipts must follow the pinned command plan",
        )
        if receipt.error is None:
            require(
                len(items) == len(plan) and receipt.applied_patch_sha256 and receipt.base_content,
                "A complete mutation receipt requires the applied patch and every command",
            )
        for item in items:
            resolved = plan[item.tool_id, item.stage_id]
            spec = resolved.stage(item.stage_id)
            if item.status != "BLOCKED":
                require_mutation_runner(spec)
            expected = spec["execution"]
            require(
                (item.argv, item.cwd, item.timeout_seconds)
                == (expected["argv"], expected["cwd"], expected["timeout_seconds"])
                and item.execution_id == execution_identity(receipt.attempt_id, lane, item),
                "Mutation command receipt differs from its pinned execution",
            )
            require(
                reported_error(
                    item.execution_id,
                    item.observations,
                    reported_ids(spec),
                    blocked=item.status == "BLOCKED",
                )
                is None,
                "Mutation observations differ from the pinned execution",
            )
            status, _ = observed_status(
                spec,
                resolved.sealed_scope(),
                item.exit_code,
                item.error,
                item.selection,
                item.observations,
            )
            require(
                item.status == status
                and (
                    item.activation is None
                    or (item.tool_id, item.stage_id, item.activation.scenario_id)
                    == (scenario.activation.tool_id, scenario.activation.stage_id, key)
                )
                and all(failure.scenario_id == key for failure in item.target_failures),
                "Mutation command receipt contradicts the observed result",
            )
            if lane_stop(lane, item, scenario):
                require(
                    receipt.error
                    and item is items[-1]
                    and (lane == "mutant" or not receipt.mutant),
                    "Mutation must stop after a blocked or unrelated result",
                )


def execution_identity(attempt_id: str, lane: str, command: CommandRef) -> str:
    return graph_identity([attempt_id, lane, command.tool_id, command.stage_id])


def record(run: ProcessRun, manifest: dict[str, Any], value: object) -> dict[str, Any]:
    state = deepcopy(_state(run, manifest))
    data = TYPE_RECORD.validate_python(value)
    if isinstance(data, Claim):
        attempt = _claim(run, state, data)
    elif isinstance(data, Result):
        receipt = data.result
        _validate_receipt(run, manifest, state, receipt)
        available = next(
            (
                item
                for item in state["attempts"][receipt.scenario_id]
                if item["id"] == receipt.attempt_id
            ),
            None,
        )
        assert available is not None
        attempt = available
        if attempt["result"] is None:
            attempt.update(status="done", reason=None, result=receipt.model_dump(mode="json"))
        else:
            require(
                MutationReceipt.model_validate(attempt["result"]) == receipt,
                "Mutation attempt already has a different receipt",
            )
    else:
        available = _latest(state, data.scenario_id)
        require(
            available and available["id"] == data.attempt_id and available["status"] != "done",
            "Reconcile the original attempt without replacing an accepted receipt",
        )
        assert available is not None
        attempt = available
        require(
            attempt["status"] in {"running", "missing"}
            or data.action == "stopped"
            and attempt["status"] == "stopped",
            "The original mutation attempt is closed",
        )
        attempt.update(status=data.action, reason=data.reason)
    run.state.facts[KEY] = state
    return {**status(run, manifest), "attempt": mutation_attempt(attempt)}


def execute(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
    scenario_id: str,
    attempt_id: str,
) -> dict[str, Any]:
    from . import worker

    return worker.execute(run, manifest, root, scenario_id, attempt_id)


def reconcile(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
    scenario_id: str,
    attempt_id: str,
    *,
    stopped: bool = False,
) -> dict[str, Any] | None:
    from . import worker

    return worker.reconcile(run, manifest, root, scenario_id, attempt_id, stopped=stopped)


def author_copy(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
) -> dict[str, Any]:
    from . import worker

    return worker.author_copy(run, manifest, root)


def clean_author_copy(run: ProcessRun, root: Path) -> None:
    from . import worker

    worker.clean_author_copy(run, root)
