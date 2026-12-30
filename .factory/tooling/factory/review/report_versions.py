"""Exact, immutable report references shared by Review and Implement."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from factory.processes.records import ProcessRepository, ProcessRun, identifier
from factory.review.protocol.shapes import ReviewReportRef
from factory.review.rule_package import pinned_policy
from factory.runtime.contracts import State
from factory.runtime.workflow_core import graph_identity, require

REFERENCE = TypeAdapter[ReviewReportRef](ReviewReportRef)


def required_repair_paths(report: dict[str, Any]) -> set[str] | None:
    """Resolve every published repair ID to exactly one concrete finding path."""
    identifiers = report.get("blocking_finding_ids", [])
    if (
        not isinstance(identifiers, list)
        or not identifiers
        or not all(isinstance(item, str) and item for item in identifiers)
    ):
        return None
    required = set(identifiers)
    if len(required) != len(identifiers):
        return None
    found = [item for item in report.get("findings", []) if item.get("finding_id") in required]
    if len(found) != len(required) or {item["finding_id"] for item in found} != required:
        return None
    paths = [item.get("path") for item in found]
    if not all(isinstance(path, str) and path for path in paths):
        return None
    return set(paths)


def versioned_report(
    run: ProcessRun, version: int | None = None
) -> tuple[ReviewReportRef, dict[str, Any]]:
    final = run.state.facts.get("final", [])
    number = version if version is not None else len(final)
    require(1 <= number <= len(final), "Code Review report version is unavailable")
    result = dict(final[number - 1]["result"])
    ref = REFERENCE.validate_python(
        {
            "review_id": run.run_id,
            "version": number,
            "snapshot_id": result["snapshot_id"],
            "sha256": graph_identity(result),
        }
    )
    return ref, result


def read_report(repo: ProcessRepository, root: Path, reference: ReviewReportRef) -> dict[str, Any]:
    ref = REFERENCE.validate_python(reference)
    run = repo.get(root, ref["review_id"])
    require(run.process == "code-review", "Report ID belongs to another process")
    pinned_policy(run)
    return require_reference(run, ref)


def origin_identity(run: ProcessRun) -> str:
    return graph_identity(
        [
            "review-origin",
            run.run_id,
            graph_identity(["process-subject", run.subject]),
            graph_identity(["process-definitions", run.definitions]),
            graph_identity(["process-handlers", run.handlers]),
        ]
    )


def require_reference(run: ProcessRun, reference: ReviewReportRef) -> dict[str, Any]:
    actual, result = versioned_report(run, reference["version"])
    require(actual == reference, "Code Review report does not match its accepted reference")
    return result


@dataclass(frozen=True)
class ManagedReviewOwner:
    run_id: str
    node_id: str
    snapshot_id: str
    obligations: str

    @property
    def key(self) -> str:
        return "implement-review-" + graph_identity(
            [self.run_id, self.node_id, self.snapshot_id, self.obligations]
        )

    @property
    def review_id(self) -> str:
        return identifier("code-review", self.key)


class ReviewClosure(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    revision: int = Field(gt=0)
    state_id: str
    terminal: Literal["completed", "cancelled"]


@dataclass(frozen=True)
class ReviewRequest:
    parent: str
    workspace: str
    origin: str
    snapshot: str
    managed: bool
    reports: tuple[ReviewReportRef, ...]
    closure: ReviewClosure | None


def owned_reviews(state: State) -> dict[str, ManagedReviewOwner]:
    if state.get("final_review", {}).get("launch") != "auto":
        return {}
    owners: dict[str, ManagedReviewOwner] = {}
    for node_id, binding in state.get("review_bindings", {}).items():
        owner = ManagedReviewOwner(
            state["run_id"], node_id, binding["snapshot_id"], binding["obligations"]
        )
        require(
            binding["key"] == owner.key
            and binding.get("review_id", owner.review_id) == owner.review_id,
            f"Review binding for {state['run_id']}/{node_id} differs from its owner",
        )
        owners[owner.review_id] = owner
    for event in state["events"]:
        if (
            event["event"] == "review_reserved"
            and (node := event.get("node"))
            and (snapshot := event.get("review_snapshot_id"))
            and (obligations := event.get("review_obligations"))
        ):
            owner = ManagedReviewOwner(state["run_id"], node, snapshot, obligations)
            require(
                event.get("request_id") == owner.key,
                f"Review reservation for {state['run_id']}/{node} differs from its owner",
            )
            owners[owner.review_id] = owner
    for event in state["events"]:
        if event["event"] == "review_linked" and (child := event.get("handoff")):
            linked = owners.get(child)
            require(
                linked is not None and linked.key == event.get("request_id"),
                f"Review {child} has no matching reservation in {state['run_id']}",
            )
    return owners


def evidence_requests(state: State) -> tuple[dict[str, ReviewRequest], frozenset[str]]:
    """Derive Review authority only from the sealed parent's reservations and links."""
    owners = owned_reviews(state)
    launch = state.get("final_review", {}).get("launch")
    managed = launch == "auto"
    links: dict[str, tuple[str, str]] = {}
    references: dict[str, dict[int, ReviewReportRef]] = {}
    closures: dict[str, ReviewClosure] = {}
    not_started: set[str] = set()
    for event in state["events"]:
        if event["event"] not in {"review_linked", "review_reconciled"}:
            continue
        child = event.get("handoff")
        require(
            launch in {"auto", "manual"}
            and bool(child and event.get("node") and event.get("request_id")),
            "Review event lacks its authorized link",
        )
        assert child is not None
        owner = owners.get(child)
        if managed:
            require(
                owner is not None
                and event.get("request_id") == owner.key
                and event.get("node") == owner.node_id,
                "Review event differs from its owning reservation",
            )
        if event["event"] == "review_reconciled":
            require(
                owner is not None and child not in closures and child not in not_started,
                "Unexpected or repeated managed Review closure",
            )
            if event.get("status") == "not_started":
                require(
                    state["status"] == "cancelled"
                    and child not in links
                    and not {"review_revision", "review_state_id", "review_origin_id"}
                    & event.keys(),
                    "Invalid Review not_started proof",
                )
                not_started.add(child)
                continue
            closure = ReviewClosure.model_validate(
                {
                    "revision": event.get("review_revision"),
                    "state_id": event.get("review_state_id"),
                    "terminal": event.get("status"),
                }
            )
            require(child in links, "Started Review has no sealed link")
            closures[child] = closure
        origin = event.get("review_origin_id")
        snapshot = owner.snapshot_id if owner else event.get("review_snapshot_id")
        require(bool(origin and snapshot), "Review link lacks its original policy or candidate")
        assert origin is not None and snapshot is not None
        link = (origin, snapshot)
        require(
            links.setdefault(child, link) == link, "Review link has conflicting origin or policy"
        )
        if reference := event.get("review_report"):
            require(
                event["event"] == "review_linked"
                and reference["review_id"] == child
                and reference["snapshot_id"] == snapshot
                and event.get("sha256") == reference["sha256"],
                "Review link differs from its accepted report",
            )
            versions = references.setdefault(child, {})
            require(
                versions.setdefault(reference["version"], reference) == reference,
                "Conflicting accepted Review versions",
            )
        else:
            require("sha256" not in event, "Review link lacks its exact accepted reference")
    require(set(owners) == set(closures) | not_started, "Missing managed Review closure")
    require(not (not_started & links.keys()), "Linked Review cannot be not_started")
    bindings = state.get("review_bindings", {}).values()
    accepted_refs = [
        ref
        for binding in bindings
        for ref in (binding.get("report"), binding.get("previous_report"))
        if ref is not None
    ]
    accepted_refs.extend(
        revision["review_report_ref"]
        for revision in state.get("corrections", [])
        if "review_report_ref" in revision
    )
    for ref in accepted_refs:
        require(
            references.get(ref["review_id"], {}).get(ref["version"]) == ref,
            "Accepted Review report lacks its original sealed link",
        )
    return {
        child: ReviewRequest(
            parent=state["run_id"],
            workspace=state["workspace"],
            origin=origin,
            snapshot=snapshot,
            managed=managed,
            reports=tuple(ref for _, ref in sorted(references.get(child, {}).items())),
            closure=closures.get(child),
        )
        for child, (origin, snapshot) in links.items()
        if child in references or child in closures
    }, frozenset(not_started)
