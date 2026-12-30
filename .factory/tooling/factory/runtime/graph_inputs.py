"""Publish typed inputs for a later orchestrator command in the same checkout."""

import re
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired

from pydantic import BaseModel, ConfigDict, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory import file_reader
from factory.database.provider import current_database
from factory.graphs.definition import load as load_definitions
from factory.isolated_runs.contracts import SHA256, FrozenIntake, IntakeSnapshot
from factory.processes.publication import identity
from factory.project.profile_io import bound_project_locations
from factory.review.review_policy import method_pin
from factory.runtime import upstream
from factory.runtime.contracts import (
    Agent,
    Config,
    Graph,
    LockedGraph,
    Node,
    Report,
    ReportDraft,
    Source,
)
from factory.runtime.lessons import Lesson
from factory.runtime.reports.finish_requirements import supplemental_nodes
from factory.runtime.scheduling import intake
from factory.runtime.state_io import parse_report, parse_report_draft
from factory.runtime.workflow_config import (
    control_config_path,
    freeze_project,
    load_config,
    reconcile_source_documents,
    scoped_checksums,
)
from factory.runtime.workflow_core import Invalid, digest, graph_identity, relative, require
from factory.runtime.workflow_graph import (
    expand_intake_checks,
    parse_graph,
    validate_assignment_lineage,
    validate_graph,
)
from factory.runtime.workflow_sources import lock_source, require_programmatic_source
from factory.tasks.contracts import Task

if TYPE_CHECKING:
    from factory.runtime.scheduling.escalation import CorrectionRequest


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProposedTask(Task, total=False):
    project_check_inputs: dict[str, list[str]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProposedGraph(TypedDict):
    sources: dict[str, Source]
    tasks: dict[str, ProposedTask]
    agents: dict[str, Agent]
    nodes: list[Node]
    after_archive: NotRequired[Literal["teacher"]]


PROPOSAL = TypeAdapter[ProposedGraph](ProposedGraph)


class QualifiedProposal(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    proposal: ProposedGraph
    config: str
    graph_sha256: SHA256
    policy_sha256: SHA256
    definition_sha256: SHA256


def publish_run_proposal(
    root: Path,
    config: Config,
    config_name: str,
    proposal: ProposedGraph,
    definition: str,
) -> str:
    snapshot = _compile_intake(root, config, proposal)
    record = QualifiedProposal(
        proposal=proposal,
        config=config_name,
        graph_sha256=snapshot.graph_sha256,
        policy_sha256=snapshot.policy_sha256,
        definition_sha256=digest(definition.encode()),
    )
    return current_database().runs.publish_input(root, "plan", record.model_dump(mode="json"))


def proposal_id(task: str) -> str | None:
    """Recognize existing content-addressed workflow inputs at the isolated entry."""
    return task if re.fullmatch(r"[0-9a-f]{64}", task) else None


def _policy_checksums(root: Path, config: Config, graph: LockedGraph) -> dict[str, str]:
    frozen = freeze_project(config, graph, root)
    reconcile_source_documents(frozen, root, graph["sources"])
    inventory = {**frozen["_files"], **frozen.get("_project_documents", {})}
    return scoped_checksums(root, inventory)


def _policy_identity(
    root: Path, config: Config, graph: LockedGraph, *, detached_runtime: bool = False
) -> str:
    files = _policy_checksums(root, config, graph)
    if detached_runtime:
        # Detached Runtime independently binds the exact transported method bytes.
        return graph_identity(files)
    review = method_pin(root, Path(config["_path"]).parent)
    return graph_identity(files if review is None else [files, review["sha256"]])


def pinned_checkout_files(root: Path, config: Config, frozen: FrozenIntake) -> set[str]:
    """Project files whose captured bytes must be available in a materialized checkout."""
    return {
        name.removeprefix("project:")
        for name in _policy_checksums(root, config, frozen.graph)
        if name.startswith("project:")
    }


def freeze_run_intake(
    root: Path,
    config: Config,
    key: str,
    *,
    config_name: str | None = None,
    definition: str | None = None,
) -> FrozenIntake:
    raw = current_database().runs.read_input(root, "plan", key)
    if isinstance(raw, dict) and "proposal" in raw:
        proposal = QualifiedProposal.model_validate(raw)
        intake = _compile_intake(root, config, proposal.proposal)
        require(
            proposal.config == config_name
            and proposal.policy_sha256 == intake.policy_sha256
            and proposal.graph_sha256 == intake.graph_sha256
            and definition is not None
            and proposal.definition_sha256 == digest(definition.encode()),
            "SOURCE_DRIFT since proposal; qualify the current inputs again",
        )
    else:
        require(bound_project_locations(root) is None, "Use a qualified runs propose input")
        intake = _compile_intake(root, config, PROPOSAL.validate_python(raw))
    return FrozenIntake(proposal_id=key, **intake.model_dump())


def _compile_intake(root: Path, config: Config, proposal: ProposedGraph) -> IntakeSnapshot:
    graph = expand_intake_checks(proposal, config)
    definitions = load_definitions(Path(config["_path"]).parent / "graphs", "implement")
    intake.configure(graph, config, definitions)
    if intake.has_verifier(config):
        intake.configure_verifier(graph, config)

    locked: LockedGraph = {
        **graph,
        "sources": {name: lock_source(root, source) for name, source in graph["sources"].items()},
    }
    require(
        not supplemental_nodes(locked),
        "Named verification checks must be in the applicable task plan",
    )
    validate_graph(locked, config, root)
    validate_assignment_lineage(locked, config)
    source_files: dict[str, str] = {}
    decomposition_directories: dict[str, str] = {}
    for source in locked["sources"].values():
        require_programmatic_source(source)
        if "path" in source:
            source_files[source["path"]] = source["content_hash"]
        if decomposition := source.get("decomposition_run"):
            publication = upstream.decomposition_publication(
                root, source["snapshot"], decomposition
            )
            require(
                publication.tasks == source["upstream_tasks"], "Decomposition changed during intake"
            )
            decomposition_directories[publication.path] = publication.checksum
    return IntakeSnapshot(
        graph=locked,
        graph_sha256=graph_identity(locked),
        policy_sha256=_policy_identity(root, config, locked),
        source_files=source_files,
        decomposition_directories=decomposition_directories,
    )


def pin_intake_policy(
    root: Path, config: Config, frozen: FrozenIntake, *, detached_runtime: bool = False
) -> FrozenIntake:
    """Bind the canonical settings for the selected execution environment."""
    return frozen.model_copy(
        update={
            "policy_sha256": _policy_identity(
                root, config, frozen.graph, detached_runtime=detached_runtime
            )
        }
    )


def check_intake_sources(root: Path, frozen: FrozenIntake, error: str) -> None:
    for name, expected in frozen.source_files.items():
        path = relative(root, name)
        require(path.is_file() and digest(file_reader.read_bytes(path)) == expected, error)
    for name, expected in frozen.decomposition_directories.items():
        directory = relative(root, name)
        publication = identity(directory)
        require(
            directory.is_dir() and publication is not None and publication["digest"] == expected,
            error,
        )


def load_run_intake(
    root: Path,
    config_path: str,
    frozen: FrozenIntake,
    *,
    config_bytes: bytes | None = None,
    detached_runtime: bool = False,
) -> Graph:
    """Verify the accepted inputs in the admitted checkout before Ledger initialization."""
    require(graph_identity(frozen.graph) == frozen.graph_sha256, "Run intake graph changed")
    check_intake_sources(root, frozen, "SOURCE_DRIFT in admitted checkout")
    config = load_config(control_config_path(root, config_path), config_bytes=config_bytes)
    require(
        _policy_identity(root, config, frozen.graph, detached_runtime=detached_runtime)
        == frozen.policy_sha256,
        "Factory policy changed since submission",
    )
    return parse_graph(frozen.graph)


def check_intake_retry(
    root: Path,
    config_path: str,
    frozen: FrozenIntake,
    *,
    config_bytes: bytes | None = None,
    detached_runtime: bool = False,
) -> None:
    try:
        load_run_intake(
            root, config_path, frozen, config_bytes=config_bytes, detached_runtime=detached_runtime
        )
        for source in frozen.graph["sources"].values():
            if decomposition := source.get("decomposition_run"):
                upstream.decomposition_publication(root, source["snapshot"], decomposition)
    except (ValueError, OSError) as error:
        raise Invalid("Request key already belongs to different inputs") from error


def pilot_digest(task: str, configured: str | None) -> str | None:
    if not task.startswith("factory-pilot:"):
        return None
    require(configured is not None, "Pilot is not authorized by this configuration")
    require(task == f"factory-pilot:sha256:{configured}", "Pilot binding mismatch")
    return configured


def load_pilot_bundle(root: Path, token: str, trusted_digest: str) -> ProposedGraph:
    """Read the exact pilot graph bound by the selected trusted configuration."""
    require(bool(re.fullmatch(r"[0-9a-f]{64}", trusted_digest)), "Invalid pilot digest")
    require(token == f"factory-pilot:sha256:{trusted_digest}", "Pilot binding mismatch")
    path = relative(root, f".factory/pilot/{trusted_digest}.json")
    payload = path.read_bytes()
    require(digest(payload) == trusted_digest, "Pilot bundle digest changed")
    graph = PROPOSAL.validate_json(payload)
    for source in graph["sources"].values():
        require(
            bool(source.get("content_hash")) and bool(source.get("hash")),
            "Pilot source is not pinned",
        )
        lock_source(root, source)
    return graph


def propose(root: Path, graph: ProposedGraph) -> str:
    """Publish a graph proposal. Validation against the selected workspace occurs at intake."""
    return current_database().runs.publish_input(
        root.resolve(), "plan", PROPOSAL.validate_python(graph)
    )


def draft_report(root: Path, draft: ReportDraft) -> str:
    return current_database().runs.publish_input(root.resolve(), "draft", parse_report_draft(draft))


def propose_plan(
    root: Path,
    execution: ProposedGraph,
    source_id: str,
    plan: str,
    *,
    decomposition_run: str | None = None,
    scope: str | list[str] = "all",
    selected_acceptance_ids: list[str] | None = None,
    directive: str | None = None,
) -> str:
    """Add the approved source and its optional Decompose envelopes to the execution design."""
    return propose(
        root,
        approved_plan_graph(
            root,
            execution,
            source_id,
            plan,
            decomposition_run=decomposition_run,
            scope=scope,
            selected_acceptance_ids=selected_acceptance_ids,
            directive=directive,
        ),
    )


def approved_plan_graph(
    root: Path,
    execution: ProposedGraph,
    source_id: str,
    plan: str,
    *,
    decomposition_run: str | None = None,
    scope: str | list[str] = "all",
    selected_acceptance_ids: list[str] | None = None,
    directive: str | None = None,
) -> ProposedGraph:
    graph = deepcopy(execution)
    source = upstream.approved_plan(root, plan, scope)
    if selected_acceptance_ids is not None:
        source["selected_acceptance_ids"] = selected_acceptance_ids
    if directive is not None:
        source["directive"] = directive
    graph["sources"][source_id] = source
    if decomposition_run is not None:
        inherited = upstream.decomposition(
            root, file_reader.read_text(relative(root, plan), encoding="utf-8"), decomposition_run
        )
        source["decomposition_run"], source["upstream_tasks"] = decomposition_run, inherited
        accepts = {node["task"]: node["id"] for node in graph["nodes"] if node["stage"] == "accept"}
        missing = inherited.keys() - graph["tasks"].keys()
        if graph["nodes"]:
            missing |= inherited.keys() - accepts.keys()
        require(not missing, f"Missing execution design for decomposed tasks: {sorted(missing)}")
        for key, original in inherited.items():
            task = graph["tasks"][key]
            task["source"] = source_id
            task["outcome"] = original["outcome"]
            task["acceptance_ids"] = original["acceptance_ids"]
            task["parent_plan_ref"] = plan
            task["contributes_to_acceptance_ids"] = original["contributes_to_acceptance_ids"]
            task["local_acceptance_criteria"] = original["local_acceptance_criteria"]
            task["depends_on"] = list(
                dict.fromkeys([*task.get("depends_on", []), *original["depends_on"]])
            )
            for node in graph["nodes"]:
                if node["task"] == key:
                    node["depends_on"] = list(
                        dict.fromkeys(
                            [*node["depends_on"], *(accepts[dep] for dep in original["depends_on"])]
                        )
                    )
    return graph


def publish_report(root: Path, report: Report) -> str:
    return current_database().runs.publish_input(root.resolve(), "submission", parse_report(report))


def propose_correction(root: Path, request: CorrectionRequest) -> str:
    from factory.runtime.scheduling.escalation import CORRECTION_REQUEST

    return current_database().runs.publish_input(
        root.resolve(), "correction", CORRECTION_REQUEST.validate_python(request)
    )


def propose_lesson(root: Path, card: Lesson) -> str:
    """Publish a Teacher-authored card for the coordinator's event and revision checks."""
    return current_database().runs.publish_input(
        root.resolve(), "lesson", card.model_dump(exclude_unset=True)
    )
