"""Evaluate Review routing with shared typed Choices and preserve their provenance."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, cast

from pydantic import ConfigDict, Field, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory.decisions.decision_contract import (
    CHOICE,
    ChoiceDefinition,
    DecisionResult,
    validate_answer,
)
from factory.processes.records import ProcessRun
from factory.project.contracts import Nonblank
from factory.review import selection
from factory.review.materials import CandidateMaterial
from factory.review.protocol.contracts import PacketSchema, wire_identity
from factory.review.protocol.diff import load_diff_context, patch_text
from factory.review.protocol.evidence import validate_evidence, validate_tool_results
from factory.review.protocol.shapes import Evidence, EvidenceList
from factory.review.receipt_view import receipt_history
from factory.runtime.workflow_core import require

type DecisionId = Literal["review-product-impact", "review-verification-scope"]
type Depth = Literal["low", "medium", "high"]
type DepthMode = Literal["auto", "low", "medium", "high"]
type Method = Literal["direct", "trace", "cross-check"]

PRODUCT_IMPACT: DecisionId = "review-product-impact"
VERIFICATION_SCOPE: DecisionId = "review-verification-scope"
DEPTHS: tuple[Depth, ...] = ("low", "medium", "high")
IMPACT_MINIMUM: dict[str, Depth] = {"minor": "low", "material": "medium", "critical": "high"}
DEFINITIONS: dict[DecisionId, ChoiceDefinition] = {
    PRODUCT_IMPACT: {
        "id": PRODUCT_IMPACT,
        "type": "choice",
        "question": "What credible consequence could this change have if it is wrong?",
        "choices": [
            {
                "value": "minor",
                "description": "The affected task still completes with the intended result. "
                "Identify the bounded effect, such as wording, layout or convenience.",
            },
            {
                "value": "material",
                "description": "A consumer could receive a wrong result or lose access to a "
                "workflow. Identify the affected group, the bounded disruption and how recovery works.",
            },
            {
                "value": "critical",
                "description": "The change could cause a wrong transfer of value, unauthorized "
                "access, lasting data loss or a comparable disruption of a key operation. Cite "
                "the specific change and the sequence that could produce that consequence.",
            },
        ],
    },
    VERIFICATION_SCOPE: {
        "id": VERIFICATION_SCOPE,
        "type": "choice",
        "question": "What evidence would distinguish correct behavior from the failure under review?",
        "choices": [
            {
                "value": "direct",
                "description": "Comparing the change or its observed output with an identified "
                "requirement or reference is sufficient. Running the operation to obtain that "
                "output still counts as direct. Name the claim and cite the reference.",
            },
            {
                "value": "trace",
                "description": "Verification requires following behavior from an event to an "
                "observable result. Name the event, the consumer and the result to check.",
            },
            {
                "value": "cross-check",
                "description": "The ordinary check could repeat the assumption under review. "
                "Identify that assumption and an independent source or method that can distinguish "
                "the outcomes. State which evidence must be obtained.",
            },
        ],
    },
}


@with_config(ConfigDict(strict=True, extra="forbid"))
class Unresolved(TypedDict):
    reason: Nonblank
    missing: Annotated[list[Nonblank], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class EvaluationError(TypedDict):
    reason: Nonblank
    source: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class DecisionSubmission(TypedDict):
    revision: NotRequired[Annotated[int, Field(gt=0)]]
    answers: NotRequired[dict[DecisionId, object]]
    unresolved: NotRequired[dict[DecisionId, Unresolved]]
    errors: NotRequired[dict[DecisionId, EvaluationError]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReintakeFact(TypedDict):
    id: Nonblank
    criterion_id: Nonblank
    description: Nonblank
    evidence: EvidenceList
    decisions: Annotated[list[DecisionId], Field(min_length=1, max_length=2)]


class DecisionRound(TypedDict):
    revision: int
    reintake: ReintakeFact | None
    accepted: dict[DecisionId, DecisionResult]
    unresolved: dict[DecisionId, Unresolved]
    errors: dict[DecisionId, EvaluationError]
    submissions: list[DecisionSubmission]


class DecisionHistory(TypedDict):
    definitions: dict[DecisionId, ChoiceDefinition]
    rounds: list[DecisionRound]


class DecisionRoute(TypedDict):
    revision: int
    impact: DecisionResult | None
    verification: DecisionResult | None
    impact_minimum: Depth | None
    depth: Depth | None
    floor: DepthMode
    requested: DepthMode
    reason: str
    unresolved: dict[DecisionId, Unresolved]
    errors: dict[DecisionId, EvaluationError]


SUBMISSION = TypeAdapter[DecisionSubmission](DecisionSubmission)
REINTAKE = TypeAdapter[ReintakeFact](ReintakeFact)
DEPTH_MODE = TypeAdapter[DepthMode](DepthMode)


def _history(run: ProcessRun) -> DecisionHistory:
    history = run.state.facts.get("review_decisions")
    if history is not None:
        return cast(DecisionHistory, history)
    return {
        "definitions": deepcopy(DEFINITIONS),
        "rounds": [
            {
                "revision": 1,
                "reintake": None,
                "accepted": {},
                "unresolved": {},
                "errors": {},
                "submissions": [],
            }
        ],
    }


def _route(run: ProcessRun, history: DecisionHistory) -> DecisionRoute:
    current = history["rounds"][-1]
    impact = current["accepted"].get(PRODUCT_IMPACT)
    verification = current["accepted"].get(VERIFICATION_SCOPE)
    minimum = IMPACT_MINIMUM[str(impact["value"])] if impact else None
    floor = DEPTH_MODE.validate_python(run.subject.get("review_mode", "auto"))
    requested = DEPTH_MODE.validate_python(
        run.state.facts.get("owner_depth", run.subject.get("review_depth", "auto"))
    )
    depth: Depth | None = None
    reason = "Review depth awaits accepted product impact and verification scope"
    if impact and minimum and verification:
        depths = [minimum]
        parts = [f"product impact {impact['value']} requires {minimum}"]
        if verification["value"] != "direct":
            depths.append("medium")
            parts.append(f"verification scope {verification['value']} requires at least medium")
        for label, mode in (("pinned review.mode", floor), ("owner request", requested)):
            if mode != "auto":
                depths.append(mode)
                parts.append(f"{label} sets a {mode} floor")
        depth = max(depths, key=DEPTHS.index)
        reason = ". ".join(parts)
    return {
        "revision": current["revision"],
        "impact": impact,
        "verification": verification,
        "impact_minimum": minimum,
        "depth": depth,
        "floor": floor,
        "requested": requested,
        "reason": reason,
        "unresolved": current["unresolved"],
        "errors": current["errors"],
    }


def decision_route(run: ProcessRun) -> DecisionRoute:
    return deepcopy(_route(run, _history(run)))


def raise_depth(run: ProcessRun, requested: object) -> DecisionRoute:
    depth = DEPTH_MODE.validate_python(requested)
    route = decision_route(run)
    order = ("auto", *DEPTHS)
    if order.index(depth) > max(
        order.index(route["requested"]), order.index(route["depth"] or route["floor"])
    ):
        run.state.facts["owner_depth"] = depth
    return decision_route(run)


def require_manifest(run: ProcessRun, manifest: dict[str, Any]) -> None:
    require(
        run.subject["manifest"] == manifest,
        "Review decision input differs from the pinned manifest",
    )


def review_materials(manifest: dict[str, Any]) -> dict[str, Any]:
    """Project only pinned primary materials, shared by intake and Reviewer jobs."""
    local = manifest.get("local_snapshot")
    rows = manifest.get("selection", [])
    main = selection.paths(rows, role="main") if rows else []
    main_paths = set(main) if main else None
    policy = manifest["project_policy"]
    return {
        **wire_identity(manifest),
        "target": manifest["target"],
        "scope": manifest["scope_files"],
        "context": manifest["context"],
        "project_policy": {
            "source": policy["source"],
            "sha256": policy["sha256"],
            "profile_id": policy["profile"]["id"],
        },
        "source_evidence": manifest["source_evidence"],
        **(
            {"candidate_files": {name: local["files"][name] for name in manifest["scope_files"]}}
            if local is not None
            else {}
        ),
        **(
            {"diff": patch_text(manifest, only=main_paths)}
            if local is not None or manifest.get("diff_file") or "diff_base64" in manifest
            else {}
        ),
        **({"test_context": [row for row in rows if row["role"] == "test"]} if main_paths else {}),
    }


def _pending(history: DecisionHistory) -> list[DecisionId]:
    accepted = history["rounds"][-1]["accepted"]
    return [key for key in history["definitions"] if key not in accepted]


def decision_packet(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    require_manifest(run, manifest)
    history = _history(run)
    current = history["rounds"][-1]
    schema = SUBMISSION.json_schema(schema_generator=PacketSchema)
    schema["properties"]["answers"]["additionalProperties"] = CHOICE.json_schema(
        schema_generator=PacketSchema
    )
    return deepcopy(
        {
            **review_materials(manifest),
            "coordinator_rules": CandidateMaterial(
                run, Path(run.subject["workspace"])
            ).worker_rules(None, audience="coordinator")
            if "rules_policy" in run.subject
            else [],
            "definitions": list(history["definitions"].values()),
            "submission_schema": schema,
            "submission_instructions": (
                "Submit only revision, answers, unresolved and errors as defined by "
                "submission_schema. Use route.revision. Submit one outcome for every pending "
                "Decision ID, keyed by that ID. For each answer, "
                "provide all option probabilities summing to one and choose the unique maximum. "
                "If evidence is insufficient, use unresolved; report evaluator failures in errors. "
                "On rejection correct the body and resubmit on the same dispatch."
            ),
            "pending": _pending(history),
            "route": _route(run, history),
            "reintake": current["reintake"],
            "check_receipts": receipt_history(run.state.facts.get("checks", {})),
        }
    )


def _store(run: ProcessRun, history: DecisionHistory) -> DecisionRoute:
    route = deepcopy(_route(run, history))
    run.state.facts["review_decisions"] = history
    return route


def _apply_answer(history: DecisionHistory, key: DecisionId, answer: object) -> None:
    current = history["rounds"][-1]
    try:
        result = validate_answer(history["definitions"][key], answer)
    except ValueError as exc:
        require(key not in current["accepted"], "Accepted Choice requires re-intake")
        current["unresolved"].pop(key, None)
        current["errors"].pop(key, None)
        message = str(exc)
        if message.startswith("UNKNOWN"):
            current["unresolved"][key] = {
                "reason": message,
                "missing": ["Evidence sufficient to distinguish the Choice options"],
            }
        else:
            current["errors"][key] = {"reason": message, "source": "shared Choice validator"}
        return
    prior = current["accepted"].get(key)
    require(not prior or prior["value"] == result["value"], "Changed Choice requires re-intake")
    current["accepted"][key] = result
    current["unresolved"].pop(key, None)
    current["errors"].pop(key, None)


def record_decisions(
    run: ProcessRun, manifest: dict[str, Any], value: object, *, managed: bool = False
) -> DecisionRoute:
    require_manifest(run, manifest)
    submission = SUBMISSION.validate_python(value)
    answers = submission.get("answers", {})
    unresolved = submission.get("unresolved", {})
    errors = submission.get("errors", {})
    ids = [*answers, *unresolved, *errors]
    require(ids and len(ids) == len(set(ids)), "Each submitted Choice needs one evaluation outcome")
    history = deepcopy(_history(run))
    current = history["rounds"][-1]
    require(
        submission.get("revision", current["revision"]) == current["revision"],
        "Review Decision submission refers to a superseded intake revision",
    )
    if managed:
        require(set(ids) == set(_pending(history)), "Managed Decisions must cover every pending ID")
    if submission in current["submissions"]:
        return decision_route(run)
    require(
        not (set(current["accepted"]) & (unresolved.keys() | errors.keys())),
        "Accepted Choice requires re-intake",
    )
    for key, answer in answers.items():
        _apply_answer(history, key, answer)
    if managed:
        require(not (answers.keys() & current["errors"].keys()), "Invalid submitted Choice answer")
    for key, problem in unresolved.items():
        current["unresolved"][key] = problem
        current["errors"].pop(key, None)
    for key, error in errors.items():
        current["errors"][key] = error
        current["unresolved"].pop(key, None)
    current["submissions"].append(deepcopy(submission))
    return _store(run, history)


def criterion_ids(manifest: dict[str, Any]) -> set[str]:
    return {
        *(
            criterion
            for assignment in manifest["assignments"]
            for criterion in assignment["criteria"]
        ),
        *(requirement["id"] for requirement in manifest["context"]["requirements"]),
    }


def check_evidence(run: ProcessRun, manifest: dict[str, Any], evidence: list[Evidence]) -> None:
    reader = CandidateMaterial(run, Path.cwd()).text if "rules_policy" in run.subject else None
    diff, diff_errors = load_diff_context(manifest, read_source=reader)
    require(not diff_errors, "; ".join(diff_errors))
    tools = {reference["tool_id"] for reference in evidence if reference["kind"] == "tool"}
    counts: dict[str, int] = {}
    if tools:
        available = run.state.facts.get("checks", {})
        _, counts, errors, _ = validate_tool_results(
            [available[key][-1] for key in sorted(tools) if available.get(key)],
            {**manifest, "checks": [check for check in manifest["checks"] if check["id"] in tools]},
        )
        require(not errors, "; ".join(errors))
    for reference in evidence:
        valid, error = validate_evidence(reference, manifest, diff, counts)
        require(valid, error)


def record_reintake(run: ProcessRun, manifest: dict[str, Any], value: object) -> DecisionRoute:
    require_manifest(run, manifest)
    fact = REINTAKE.validate_python(value)
    decisions = fact["decisions"]
    require(len(set(decisions)) == len(decisions), "Re-intake names each affected Choice once")
    require(fact["criterion_id"] in criterion_ids(manifest), "Unknown re-intake criterion")
    history = deepcopy(_history(run))
    for previous in history["rounds"]:
        if (prior := previous["reintake"]) is None:
            continue
        if prior["id"] == fact["id"]:
            require(prior == fact, "Re-intake fact ID already binds different evidence")
            return decision_route(run)
    check_evidence(run, manifest, fact["evidence"])
    current = history["rounds"][-1]
    require(current["submissions"], "Re-intake requires an earlier evaluation")
    history["rounds"].append(
        {
            "revision": current["revision"] + 1,
            "reintake": fact,
            "accepted": {
                key: result for key, result in current["accepted"].items() if key not in decisions
            },
            "unresolved": {
                key: problem
                for key, problem in current["unresolved"].items()
                if key not in decisions
            },
            "errors": {
                key: error for key, error in current["errors"].items() if key not in decisions
            },
            "submissions": [],
        }
    )
    return _store(run, history)
