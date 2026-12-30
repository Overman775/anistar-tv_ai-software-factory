"""Seal a verified archive and restore the accepted Git result on the host."""

import asyncio
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from io import RawIOBase
from itertools import islice
from pathlib import Path
from typing import Annotated, BinaryIO, cast

from pydantic import Field

from factory.checks.contracts import ExecutableCheck
from factory.contracts.runs import (
    FactSource,
    LedgerFact,
    RunAddress,
    RunArtifact,
    RunDiagnostic,
    RunReport,
    RunUpdate,
    ledger_source_id,
    same_ledger_fact,
)
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_state,
    isolated_run_history,
    review_db,
    workflow_db,
)
from factory.database.sqlite.adapter import ArtifactPlacement, artifact_file
from factory.database.sqlite.isolated_run_registry import (
    ArtifactCheckpoint,
    Registry,
    _check_replay_authority,
    _find,
    _loss_proof,
    _require_before_start,
    _require_run,
    verify_accepted_facts,
)
from factory.database.sqlite.sqlite_history_repository import (
    Inventory,
    _inventory,
    accepted_inventory,
    export_member,
)
from factory.database.sqlite.sqlite_result_receipt import bound_result, operational_receipt
from factory.database.sqlite.sqlite_result_receipt import read_result_receipt as read_result_receipt
from factory.isolated_runs.archive_files import (
    AbsentGit,
    BeforeStartEvidence,
    BeforeStartProof,
    CheckEvidence,
    JournalEvidence,
    LastConfirmedStatus,
    LostEvidence,
    ReceiptEvidence,
    ReceiptGap,
    ReceiptGit,
    ReceiptGitEvidence,
    ReceiptReview,
    ReceiptWaits,
    ResultReceipt,
)
from factory.isolated_runs.archive_files import (
    _private_start as _private_start,
)
from factory.isolated_runs.contracts import (
    CLOSED_JOURNAL_BYTES,
    CLOSED_JOURNAL_MEMBERS,
    COLLECT_HEADER_BYTES,
    COLLECT_OUTPUT,
    LIVE_COLLECT_SECONDS,
    SHA256,
    ClosedJournal,
    CollectedArtifacts,
    CollectReceipt,
    CollectRequest,
    Record,
    Result,
    Run,
    decode_collect,
    owned_outputs,
)
from factory.isolated_runs.docker import Container
from factory.isolated_runs.environment import (
    Environment,
    Resource,
    read_collect_header,
    read_collected_artifacts,
)
from factory.isolated_runs.git_archive import (
    BUNDLE_NAME,
    GitArchive,
    PrivateGitBase,
    RetainedGit,
    capture_git,
    retain_git_bundle,
    retain_local_git,
    verify_owner_git_base,
    verify_retained_git,
)
from factory.isolated_runs.opensandbox_contracts import SandboxResource
from factory.isolated_runs.probe_deadline import probe_deadline, time_left
from factory.isolated_runs.project import run_directory
from factory.isolated_runs.receiver_read import (
    captured_process_status,
    project_ledger_fact,
    read_process,
    result_from_state,
)
from factory.isolated_runs.receiver_records import ObservationView, Process
from factory.isolated_runs.run_logs import LOG_NAME, CommandLog
from factory.isolated_runs.scheduler import wait_totals
from factory.isolated_runs.service import protected_directory
from factory.paths import MEMORY as BASE
from factory.review.report_versions import evidence_requests
from factory.runtime import verification
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.contracts import (
    Config,
    Dispatch,
    ExecutionReceipt,
    FinishRequirements,
    LedgerEvent,
    LockedGraph,
    Node,
    State,
)
from factory.runtime.history import report_history
from factory.runtime.history.artifact_ref import (
    ARTIFACT_CHUNK_BYTES,
    ARTIFACT_PAGE_BYTES,
    ARTIFACT_PAGE_ITEMS,
    ArtifactEntry,
    ArtifactPage,
    ArtifactRange,
    Descriptor,
)
from factory.runtime.reports import finish_requirements
from factory.runtime.transitions.checks import command_description
from factory.runtime.workflow_config import control_config_path, load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity, require
from factory.tasks.contracts import Task


@dataclass
class CheckStart:
    ordinal: int
    node: str
    graph: LockedGraph
    config: Config
    approval: LedgerEvent | None = None


@dataclass(frozen=True)
class CheckHistory:
    attempts: dict[tuple[str, str], Dispatch]
    started: dict[str, CheckStart]
    finished: dict[str, tuple[int, LedgerEvent]]
    verification_started: dict[tuple[str, str], int]

    @classmethod
    def from_state(cls, state: State) -> CheckHistory:
        attempts: dict[tuple[str, str], Dispatch] = {}
        for key, attempt in state["nodes"].items():
            if dispatch := attempt.get("dispatch_id"):
                attempts[key, dispatch] = attempt
        started: dict[str, CheckStart] = {}
        finished: dict[str, tuple[int, LedgerEvent]] = {}
        verification_started: dict[tuple[str, str], int] = {}
        awaiting_approval: dict[str, list[CheckStart]] = {}
        graph, config = state["graph"], state["config"]
        events = state["events"]
        for index in range(len(events) - 1, -1, -1):
            event = events[index]
            kind, node = event["event"], event.get("node")
            if kind == "invalidated" and node is not None:
                previous = event.get("previous")
                if previous is not None and "dispatch_id" in previous:
                    attempt = cast(Dispatch, previous)
                    attempts.setdefault((node, attempt["dispatch_id"]), attempt)
            for key, attempt in event.get("previous_nodes", {}).items():
                if dispatch := attempt.get("dispatch_id"):
                    attempts.setdefault((key, dispatch), attempt)
            if kind == "verification_started":
                ticket = event.get("dispatch_id")
                require(node is not None and ticket is not None, "Missing verification attempt")
                assert node is not None and ticket is not None
                require((node, ticket) not in verification_started, "Duplicate verification start")
                verification_started[node, ticket] = index
            elif kind == "check_started" and (execution_id := event.get("execution_id")):
                require(node is not None and execution_id not in started, "Invalid command start")
                assert node is not None
                snapshot = CheckStart(index, node, graph, config)
                started[execution_id] = snapshot
                awaiting_approval.setdefault(node, []).append(snapshot)
            elif kind == "check_finished" and (execution_id := event.get("execution_id")):
                require(execution_id not in finished, "Duplicate command completion")
                finished[execution_id] = index, event
            elif kind == "approval_resumed" and node is not None:
                for earlier in awaiting_approval.pop(node, []):
                    earlier.approval = event
                if added := event.get("added_scope"):
                    binding = next((n for n in graph["nodes"] if n["id"] == node), None)
                    require(binding is not None, "Missing approval scope owner")
                    assert binding is not None
                    task_id = binding["task"]
                    task = graph["tasks"][task_id]
                    require(
                        task["scope"][-len(added) :] == added, "Historical approval scope differs"
                    )
                    graph = {
                        **graph,
                        "tasks": {
                            **graph["tasks"],
                            task_id: {**task, "scope": task["scope"][: -len(added)]},
                        },
                    }
            graph = event.get("previous_graph", graph)
            config = event.get("previous_config", config)
        return cls(attempts, started, finished, verification_started)


@dataclass(frozen=True)
class CheckAuthority:
    node: Node
    task: Task
    requirements: FinishRequirements
    policy_hash: str
    commands: dict[str, ExecutableCheck]

    def criterion(self, spec: ExecutableCheck) -> str:
        return graph_identity(
            {
                "node": self.node,
                "task": self.task,
                "requirements": self.requirements,
                "policy_hash": self.policy_hash,
                "check": spec["id"],
                "criteria": spec["criteria"],
            }
        )


def _command_authority(
    state: State,
    start: CheckStart,
    attempt: Dispatch,
    node_id: str,
    engine: bool,
) -> CheckAuthority:
    node = next((item for item in start.graph["nodes"] if item["id"] == node_id), None)
    require(node is not None, "Archived check has no historical node")
    assert node is not None
    task = start.graph["tasks"][node["task"]]
    policy = start.config["_project"]["hash"]
    if engine:
        require(
            node["stage"] == "verify"
            and not node.get("owns")
            and not any(key in attempt for key in ("assignment", "handle", "role", "prompt")),
            "Archived verification was not scheduler-owned",
        )
        historical: State = {**state, "graph": start.graph, "config": start.config}
        requirements = finish_requirements.for_node(historical, node, engine=True)
    else:
        assignment = attempt.get("assignment")
        require(
            assignment is not None
            and assignment["node"] == node
            and assignment["task"] == task
            and assignment["source"] == start.graph["sources"][task["source"]]
            and assignment["policy_hash"] == policy,
            "Archived worker check assignment differs",
        )
        assert assignment is not None
        requirements = assignment["requirements"]
    return CheckAuthority(
        node,
        task,
        requirements,
        policy,
        {
            spec["id"]: spec
            for spec in requirements["allowed_checks"]
            if spec["kind"] != "observation"
        },
    )


def _engine_grant(
    state: State, start: CheckStart, attempt: Dispatch, node: Node, receipt: ExecutionReceipt
) -> bool:
    historical: State = {
        **state,
        "config": start.config,
        "graph": start.graph,
        "nodes": {node["id"]: attempt},
        "events": [start.approval] if start.approval is not None else [],
    }
    return verification.grant_for(historical, node, receipt) == receipt.get("engine_grant")


def _validate_command_result(
    run_id: str, execution_id: str, receipt: ExecutionReceipt, spec: ExecutableCheck
) -> None:
    require(
        receipt["run_id"] == run_id
        and receipt["output"] == f"{BASE}/history/{run_id}/checks/{execution_id}.log"
        and receipt["spec"] == spec
        and receipt["status"] in {"PASS", "FAIL", "BLOCKED"},
        "Archived command identity or assigned check differs",
    )
    result = receipt.get("result")
    require(
        result is not None
        and "ended_at" in receipt
        and result["execution_id"] == execution_id
        and result["id"] == spec["id"]
        and result["execution"] == spec["execution"]
        and result["command"] == command_description(spec["execution"])
        and result["cwd"] == spec["execution"]["cwd"]
        and result["category"] == spec["category"]
        and result["criteria"] == spec["criteria"]
        and result["method"] == spec["method"]
        and result["kind"] == spec["kind"]
        and result["result"] == receipt["status"]
        and (result["result"] != "PASS" or result["exit_code"] == 0)
        and (result["result"] != "FAIL" or result["exit_code"] not in {None, 0})
        and result["evidence"] == receipt["output"]
        and (receipt["status"] == "BLOCKED" or receipt.get("output_hash") is not None),
        "Check result provenance differs",
    )


def _recorded_launch_drift(receipt: ExecutionReceipt, first_child: ExecutionReceipt | None) -> bool:
    if receipt["status"] != "BLOCKED" or receipt["result"]["exit_code"] is not None:
        return False
    launch_errors = {"Command inputs drifted before launch", "Command inputs drifted before stage"}
    error = receipt.get("error")
    if error in launch_errors or error == "Verification inputs changed since reservation":
        return True
    if first_child is None:
        return False
    child_error = first_child.get("error")
    return (
        first_child["status"] == "BLOCKED"
        and first_child["result"]["exit_code"] is None
        and child_error in launch_errors
        and error == f"Composite stage {first_child['spec']['id']}: {child_error}"
    )


def _command_receipts(state: State) -> dict[str, tuple[CheckAuthority, bool]]:
    """Validate each execution against the attempt and command registered at its start."""
    executions = state.get("executions", {})
    history = CheckHistory.from_state(state)
    parents = {key for key, receipt in executions.items() if "composite_parent" not in receipt}
    require(
        parents == history.started.keys() == history.finished.keys(),
        "Archived command intents and completions differ from recorded receipts",
    )
    run_id = state["run_id"]
    authorities: dict[tuple[str, str, int, int], CheckAuthority] = {}
    verified: dict[str, tuple[CheckAuthority, bool]] = {}
    for execution_id, receipt in executions.items():
        if "composite_parent" in receipt:
            continue
        node, dispatch = receipt["node_id"], receipt["dispatch_id"]
        identity = node, dispatch
        attempt = history.attempts.get(identity)
        start = history.started.get(execution_id)
        completion = history.finished.get(execution_id)
        require(
            attempt is not None
            and start is not None
            and completion is not None
            and start.ordinal < completion[0]
            and start.node == node
            and completion[1].get("node") == node
            and completion[1].get("dispatch_id") == dispatch
            and completion[1].get("result") == receipt["status"]
            and execution_id
            == CheckExecution.request_key(run_id, node, dispatch, receipt["request_id"]),
            "Archived check start, completion or dispatch differs",
        )
        assert attempt is not None and start is not None
        engine = "assignment" not in attempt
        require(
            (identity in history.verification_started) == engine, "Archived check authority differs"
        )
        cache_key = node, dispatch, id(start.graph), id(start.config)
        authority = authorities.get(cache_key)
        if authority is None:
            authority = _command_authority(state, start, attempt, node, engine)
            authorities[cache_key] = authority
        spec = authority.commands.get(receipt["spec"]["id"])
        source = start.graph["sources"][authority.task["source"]]["hash"]
        require(
            spec is not None and receipt["source_hash"] == source,
            "Archived check source or assignment differs",
        )
        assert spec is not None
        _validate_command_result(run_id, execution_id, receipt, spec)
        authoritative = True
        if engine:
            require(
                history.verification_started[identity] < start.ordinal
                and receipt["request_id"] == "engine:" + spec["id"]
                and bool(receipt.get("engine_grant")),
                "Archived engine request differs",
            )
            authoritative = _engine_grant(state, start, attempt, authority.node, receipt)
        else:
            require("engine_grant" not in receipt, "Archived worker check has an engine grant")
        verified[execution_id] = authority, authoritative

        stages = receipt.get("composite_stages", [])
        check_ids = spec["execution"].get("stages", [])
        require(
            [stage["spec"]["id"] for stage in stages] == check_ids
            and len(set(check_ids)) == len(check_ids)
            and (
                not stages
                or receipt["status"] != "PASS"
                or spec["kind"] != "tests"
                or any(stage["spec"]["kind"] == "tests" for stage in stages)
            ),
            "Archived composite stage order or test proof differs",
        )
        skipped = False
        first_child: ExecutionReceipt | None = None
        for index, stage in enumerate(stages):
            child_spec = authority.commands.get(stage["spec"]["id"])
            child_id = stage["execution_id"]
            require(
                child_spec is not None
                and child_spec == stage["spec"]
                and not child_spec["execution"].get("stages")
                and child_id == f"{execution_id}-{stage['spec']['id']}"
                and stage["output"] == f"{BASE}/history/{run_id}/checks/{child_id}.log",
                "Archived composite stage assignment differs",
            )
            assert child_spec is not None
            child = executions.get(child_id)
            if child is None:
                require(receipt["status"] != "PASS", "Passing composite lacks a stage receipt")
                skipped = True
                continue
            require(
                not skipped
                and child.get("composite_parent") == execution_id
                and child["node_id"] == node
                and child["dispatch_id"] == dispatch
                and child["source_hash"] == source
                and child["request_id"] == receipt["request_id"]
                and child.get("engine_grant") == receipt.get("engine_grant")
                and child["output"] == stage["output"]
                and (receipt["status"] != "PASS" or child["status"] == "PASS")
                and (authoritative or child["status"] == "BLOCKED")
                and not child.get("composite_stages"),
                "Archived composite child provenance differs",
            )
            _validate_command_result(run_id, child_id, child, child_spec)
            if index == 0:
                first_child = child
            require(child_id not in verified, "Duplicate archived composite child")
            launched = not (
                child["status"] == "BLOCKED"
                and child["result"]["exit_code"] is None
                and child.get("error")
                in {
                    "Command inputs drifted before stage",
                    "Verification inputs changed since reservation",
                }
            )
            verified[child_id] = authority, authoritative and launched
        require(
            authoritative or _recorded_launch_drift(receipt, first_child),
            "Archived engine grant differs",
        )
    require(executions.keys() == verified.keys(), "Unbound archived command receipt")
    return verified


def read_closed_journal(
    db: sqlite3.Connection, run_id: str, result: Result
) -> tuple[Inventory, JournalEvidence, tuple[CheckEvidence, ...]]:
    """Read one verified working journal on the caller's stable SQLite transaction."""
    require(db.in_transaction, "Closed journal requires a stable read transaction")
    item = _inventory(db, run_id)
    documents = item.verify_artifacts(db)
    checks = _journal_checks(item.state, item.descriptors, documents, result)
    packet_digest, lessons_digest = item.evidence.digests()
    return (
        item,
        JournalEvidence(
            seal=item.seal,
            inventory_digest=item.inventory_digest,
            packet_digest=packet_digest,
            lessons_digest=lessons_digest,
            teacher_seed_id=item.state.get("teacher_seed_id"),
        ),
        checks,
    )


def _journal_checks(
    state: State,
    descriptors: dict[str, Descriptor],
    documents: dict[tuple[str, str], object],
    result: Result,
) -> tuple[CheckEvidence, ...]:
    run_id = state["run_id"]
    actual: Result | None
    if (
        state["origin"] == "direct"
        and state["status"] == "completed"
        and "isolated_accepted_sha" not in state
    ):
        actual = Result(outcome="completed", reason=state["summary"])
    else:
        actual = result_from_state(state)
    require(actual == result, "Archive journal terminal result differs")
    checks = []
    executions = state.get("executions", {})
    verified_commands = _command_receipts(state)
    for execution_id, receipt in sorted(executions.items()):
        output = receipt["output"]
        evidence_sha = receipt.get("output_hash")
        attachment = descriptors.get(output)
        if evidence_sha is not None:
            require(
                attachment is not None
                and attachment.sha256 == evidence_sha
                and attachment.kind == "check"
                and attachment.node_id == receipt["node_id"]
                and attachment.dispatch_id == receipt["dispatch_id"]
                and attachment.document_id is None,
                "Check evidence inventory differs",
            )
        authority, authoritative = verified_commands[execution_id]
        spec = receipt["spec"]
        command = digest(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode())
        checks.append(
            CheckEvidence.model_validate(
                {
                    "check_id": spec["id"],
                    "dispatch_id": receipt["dispatch_id"],
                    "criterion_sha256": authority.criterion(spec),
                    "source_sha256": receipt["source_hash"],
                    "command_sha256": command,
                    "outcome": receipt["status"],
                    "evidence": output,
                    "evidence_sha256": evidence_sha,
                    "origin": "independent" if authoritative else "unknown",
                    "execution_id": execution_id,
                    "receipt_sha256": graph_identity(receipt),
                }
            )
        )
    for dispatch, ref in sorted(state.get("report_index", {}).items()):
        node_id = ref["node_id"]
        output = ref["path"]
        evidence_sha = ref["sha256"]
        attachment = descriptors.get(output)
        require(
            attachment is not None
            and attachment.document_id is not None
            and (attachment.kind, attachment.node_id, attachment.dispatch_id, attachment.sha256)
            == ("report", node_id, dispatch, evidence_sha),
            "Agent report inventory differs",
        )
        require(ref["run_id"] == run_id and ref["dispatch_id"] == dispatch, "Report index differs")
        assert attachment is not None and attachment.document_id is not None
        archived = report_history.verify_reference(ref, documents["report", attachment.document_id])
        report = archived["report"]
        assignment = archived["assignment"]
        for citation in report["checks"]:
            if not (citation_id := citation.get("execution_id")):
                continue
            cited = executions.get(citation_id)
            require(
                cited is not None
                and cited["run_id"] == run_id
                and cited["node_id"] == node_id
                and cited["dispatch_id"] == dispatch
                and cited["source_hash"] == report["source_hash"]
                and citation == cited.get("result"),
                "Archived report cites a different command receipt",
            )
        criteria = graph_identity(
            {
                "task": assignment["task"],
                "node": assignment["node"],
                "requirements": assignment["requirements"],
                "policy_hash": assignment["policy_hash"],
            }
        )
        checks.append(
            CheckEvidence(
                check_id=node_id,
                dispatch_id=dispatch,
                criterion_sha256=criteria,
                source_sha256=report["source_hash"],
                command_sha256=None,
                outcome=report["outcome"],
                evidence=output,
                evidence_sha256=evidence_sha,
                origin="agent",
                receipt_sha256=ref["content_identity"],
            )
        )
    return tuple(checks)


def write_result_receipt(db: sqlite3.Connection, receipt: ResultReceipt) -> str:
    validated = ResultReceipt.model_validate_json(receipt.model_dump_json())
    return graph_documents.write(db, "result-receipt", validated.model_dump(mode="json"))


_TERMINAL_INPUT = "terminal-input"
_COLLECT_DESCRIPTOR = "transfer.json"
_CAPTURE = "capture.json"
_COMPLETE = "complete.json"

type _DirectoryIdentity = tuple[int, int]
type _FileIdentity = tuple[int, int, int, int, int]
type _MarkerIdentity = tuple[_FileIdentity, str]


class _RetainedTransfer(Record):
    request: CollectRequest
    receipt: CollectReceipt
    parent_identity: Annotated[_DirectoryIdentity, Field(strict=False)]
    file_identity: Annotated[_FileIdentity, Field(strict=False)]


class _ClosureCapture(Record):
    request: CollectRequest
    cessation: ObservationView
    control_file: Annotated[tuple[int, int], Field(strict=False)]
    source_file: Annotated[tuple[int, int], Field(strict=False)] | None
    checkout: Annotated[tuple[int, int], Field(strict=False)] | None
    staged: int
    next_fact: int
    seal: SHA256
    journal_identity: SHA256
    local_process: Process | None


@dataclass(frozen=True)
class TerminalPayload:
    path: Path
    parent_identity: _DirectoryIdentity
    file_identity: _FileIdentity


@dataclass(frozen=True)
class _TerminalTransfer:
    descriptor: _RetainedTransfer
    marker: _MarkerIdentity
    payload: TerminalPayload
    present: bool


def _cessation_evidence(view: ObservationView) -> ObservationView:
    return ObservationView.model_validate(
        view.model_dump(
            include={
                "run_id",
                "process",
                "journal",
                "result",
                "start_receipt",
                "worker_scope",
                "worker_evidence",
                "active_commands",
                "worker_confirmations_pending",
            }
        )
    )


def _check_cessation(run: Run, request: CollectRequest, view: ObservationView) -> None:
    source = request.source
    started = run.started_at is not None or run.start_confirmed or view.start_receipt is not None
    require(
        run.observer_pending is None
        and run.result == view.result == request.result
        and view.run_id == run.id == source.address.run_id
        and view.journal == run.journal
        and view.process in {"exited", "unstarted"}
        and (not started or view.process == "exited")
        and not view.active_commands
        and not view.worker_confirmations_pending
        and not any(proof.status in {"active", "unknown"} for proof in view.worker_evidence),
        "Terminal Runtime cessation is unproved",
    )
    if run.start_attempt_id is not None and (run.intake is not None or run.pilot_bundle_sha256):
        require(view.worker_scope is not None, "Terminal Runtime lacks its worker scope")
    if view.worker_scope is not None:
        scope = view.worker_scope
        require(
            (scope.address, scope.resource_id, scope.start_attempt_id)
            == (source.address, source.resource_id, source.start_attempt_id),
            "Terminal worker scope differs",
        )
    if run.mode == "container" and run.start_confirmed:
        start = view.start_receipt
        require(
            start is not None
            and (start.run_id, start.resource_id, start.start_attempt_id)
            == (run.id, source.resource_id, source.start_attempt_id),
            "Terminal start receipt differs",
        )


def _same_file_cessation(directory: Path, view: ObservationView) -> Process | None:
    process = read_process(directory, "receiver")
    require(
        captured_process_status(process) == view.process
        and read_process(directory, "receiver") == process,
        "Original local receiver cessation is unproved",
    )
    return process


def _validate_capture(
    root: Path, run: Run, capture: _ClosureCapture, *, complete: bool = False
) -> ArtifactCheckpoint:
    request = capture.request
    require(
        request.purpose == "closure"
        and request.profile_id == run.profile_id
        and request.collection == run.collection
        and request.source.resource_id == run.resource_id
        and request.source.start_attempt_id == run.start_attempt_id,
        "Private closure belongs to another owner or attempt",
    )
    _check_cessation(run, request, capture.cessation)
    registry = Registry(root)
    placement = ArtifactPlacement(capture.control_file, capture.source_file)
    absent = False
    if run.mode == "worktree":
        checkout = Path(request.source.resource_id)
        try:
            original = checkout.lstat()
        except FileNotFoundError:
            require(
                complete
                and not placement.same_file
                and capture.source_file is not None
                and run.copy_grant is not None
                and run.copy_grant.checkout.root.directory == checkout,
                "Original checkout is missing before complete separate capture",
            )
            absent = True
        else:
            require(
                stat.S_ISDIR(original.st_mode)
                and (original.st_dev, original.st_ino) == capture.checkout,
                "Original checkout was replaced or is unsafe",
            )
            if run.copy_grant is not None:
                run.copy_grant.verify()
    checkpoint = (
        registry.closed_checkpoint(request.source, placement)
        if absent
        else registry.artifact_checkpoint(request.source)
    )
    require(
        (placement, capture.next_fact, capture.staged)
        == (checkpoint.placement, checkpoint.fact.next_fact, checkpoint.next_artifact),
        "Private closure storage placement or staged prefix changed",
    )
    if checkpoint.placement.same_file:
        require(
            _same_file_cessation(run_directory(root, run.id) / "receiver", capture.cessation)
            == capture.local_process,
            "Original local receiver process identity changed",
        )
    return checkpoint


def closed_facts(journal: ClosedJournal) -> Iterator[LedgerFact]:
    state = isolated_run_history.closed_state(journal)
    for index, event in enumerate(state["events"]):
        yield project_ledger_fact(state["run_id"], index, event)


def _verify_closed_prefix(
    root: Path, checkpoint: ArtifactCheckpoint, journal: ClosedJournal
) -> None:
    source = journal.source
    run_id = source.address.run_id
    with workflow_db.read_only(), workflow_db.database(root, control=True) as db:
        db.execute("BEGIN")
        position = checkpoint.fact.next_fact
        sealed = isolated_run_history.closed_state(journal)
        require(
            position <= len(sealed["events"]), "Sealed events are shorter than the committed prefix"
        )
        expected = (
            project_ledger_fact(run_id, index, sealed["events"][index]) for index in range(position)
        )
        persisted = db.execute(
            """SELECT source_id,payload FROM run_observations
               WHERE run_id=? AND source_id LIKE 'ledger:%' ORDER BY seq""",
            (run_id,),
        )
        for index, fact in enumerate(expected):
            row = persisted.fetchone()
            require(
                row is not None
                and row[0] == ledger_source_id(run_id, index)
                and same_ledger_fact(RunUpdate.model_validate_json(row[1]), fact),
                "Closed journal differs from a committed Ledger fact",
            )
        require(persisted.fetchone() is None, "Unexpected committed Ledger fact after its position")
        if checkpoint.placement.same_file:
            artifacts.verify_original_inventory(db, run_id, journal.entries)
        else:
            prefix = artifacts.verified_incoming(db, run_id)
            require(
                len(prefix) == checkpoint.next_artifact
                and prefix == journal.entries[: len(prefix)],
                "Closed journal differs from the committed artifact prefix",
            )


def _check_journal(journal: ClosedJournal, request: CollectRequest) -> None:
    require(
        (journal.source, journal.profile_id, journal.collection, journal.result)
        == (request.source, request.profile_id, request.collection, request.result)
        and result_from_state(isolated_run_history.closed_state(journal)) == journal.result,
        "Closed journal belongs to another result or launch",
    )
    documents = isolated_run_history.verify_closed_journal(journal)
    _journal_checks(
        isolated_run_history.closed_state(journal),
        {entry.descriptor.path: entry.descriptor for entry in journal.entries},
        documents,
        journal.result,
    )


@contextmanager
def _open_private(directory: Path, name: str, *, forbidden_mode: int = 0o077) -> Iterator[BinaryIO]:
    protected_directory(directory, os.geteuid(), forbidden_mode)
    parent = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as file:
            info = os.fstat(descriptor)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600,
                "Private collect output has unsafe ownership",
            )
            yield file
            final = os.fstat(descriptor)
            require(
                (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                == (final.st_size, final.st_mtime_ns, final.st_ctime_ns)
                and os.path.samestat(final, os.stat(name, dir_fd=parent, follow_symlinks=False)),
                "Private collect output changed during verification",
            )
    finally:
        os.close(parent)


def _read_private[T: Record](directory: Path, name: str, model: type[T], limit: int) -> T:
    with _open_private(directory, name) as stream:
        return decode_collect(model, stream.read(limit + 1), limit)


def _file_identity(info: os.stat_result) -> _FileIdentity:
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _directory_identity(directory: Path) -> _DirectoryIdentity:
    protected_directory(directory, os.geteuid(), 0o077)
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode), "Private transfer parent was replaced")
    return info.st_dev, info.st_ino


def _private_names(directory: Path, limit: int) -> set[str]:
    with os.scandir(directory) as entries:
        names = {entry.name for entry in islice(entries, limit + 1)}
    require(len(names) <= limit, "Unexpected private closure files")
    return names


def _read_marker[T: Record](
    directory: Path, name: str, model: type[T]
) -> tuple[T, _MarkerIdentity]:
    with _open_private(directory, name) as stream:
        data = stream.read(COLLECT_HEADER_BYTES + 1)
        return (
            decode_collect(model, data, COLLECT_HEADER_BYTES),
            (_file_identity(os.fstat(stream.fileno())), digest(data)),
        )


def _terminal_transfer(directory: Path) -> _TerminalTransfer:
    parent = _directory_identity(directory)
    transfer, marker = _read_marker(directory, _COLLECT_DESCRIPTOR, _RetainedTransfer)
    names = _private_names(directory, 2)
    present = COLLECT_OUTPUT in names
    require(
        names - {COLLECT_OUTPUT} == {_COLLECT_DESCRIPTOR}
        and parent == transfer.parent_identity
        and transfer.receipt.request == transfer.request.identity
        and transfer.receipt.size <= transfer.request.output_limit
        and transfer.file_identity[2] == transfer.receipt.size,
        "Private collect transfer descriptor differs",
    )
    payload = TerminalPayload(directory / COLLECT_OUTPUT, parent, transfer.file_identity)
    if present:
        with _open_private(directory, COLLECT_OUTPUT) as stream:
            require(
                _file_identity(os.fstat(stream.fileno())) == payload.file_identity,
                "Private collect output was replaced",
            )
    return _TerminalTransfer(transfer, marker, payload, present)


def _read_retained(directory: Path) -> _RetainedTransfer:
    transfer = _terminal_transfer(directory)
    require(transfer.present, "Private collect output is missing")
    return transfer.descriptor


@contextmanager
def _read_retained_file(directory: Path, transfer: _RetainedTransfer) -> Iterator[BinaryIO]:
    with _open_private(directory, COLLECT_OUTPUT) as stream:
        require(
            _file_identity(os.fstat(stream.fileno())) == transfer.file_identity,
            "Private collect output identity differs",
        )
        measured = sha256()
        while chunk := stream.read(ARTIFACT_CHUNK_BYTES):
            measured.update(chunk)
        require(measured.hexdigest() == transfer.receipt.sha256, "Private output digest differs")
        stream.seek(0)
        yield stream


def _transferred_journal(
    directory: Path, request: CollectRequest, transfer: _RetainedTransfer
) -> ClosedJournal:
    require(transfer.request == request, "Retained journal request changed")
    with _read_retained_file(directory, transfer) as stream:
        payload = read_collect_header(stream, CLOSED_JOURNAL_BYTES)
        require(not stream.read(1), "Unexpected data after the closed journal")
        return decode_collect(ClosedJournal, payload, CLOSED_JOURNAL_BYTES)


def _read_journal(
    root: Path,
    directory: Path,
    request: CollectRequest,
    checkpoint: ArtifactCheckpoint,
) -> ClosedJournal:
    if checkpoint.placement.same_file:
        with workflow_db.read_only(), workflow_db.database(root, control=True) as db:
            db.execute("BEGIN")
            journal = isolated_run_history.capture_closed_journal(db, root, request)
    else:
        journal = _transferred_journal(directory, request, _read_retained(directory))
    _check_journal(journal, request)
    _verify_closed_prefix(root, checkpoint, journal)
    return journal


def _terminal_group(entries: tuple[ArtifactEntry, ...], start: int) -> tuple[ArtifactEntry, ...]:
    """Choose a contiguous page. A large original travels on its own."""
    until = start
    bodies = metadata = 0
    for entry in entries[start : start + ARTIFACT_PAGE_ITEMS]:
        item = entry.descriptor
        bodies += item.size
        # Both artifacts and sealed_artifacts store these UTF-8 fields.
        metadata += 2 * sum(len(v.encode()) for v in item.logical() if isinstance(v, str))
        if metadata > COLLECT_HEADER_BYTES or (until > start and bodies > ARTIFACT_PAGE_BYTES):
            break
        until += 1
    # Request digests have a fixed width. Measure the actual JSON escaping separately.
    while until > start:
        group = entries[start:until]
        header = CollectedArtifacts(
            request="0" * 64, head=len(entries), entries=group, deferred=False
        )
        if len(header.model_dump_json().encode()) <= COLLECT_HEADER_BYTES:
            return group
        until -= 1
    raise Invalid("Terminal artifact metadata or header exceeds its limit")


def _terminal_window(group: tuple[ArtifactEntry, ...]) -> ArtifactRange:
    # A range needs a positive budget even when every body is empty.
    size = sum(entry.descriptor.size for entry in group)
    return ArtifactRange(group[0].ordinal, group[-1].ordinal + 1, len(group), max(1, size))


def _verify_terminal_page(
    stream: BinaryIO, request: CollectRequest, receipt: CollectReceipt, journal: ClosedJournal
) -> int:
    window = request.window
    require(window is not None and window.until <= len(journal.entries), "Invalid terminal range")
    assert window is not None
    group = journal.entries[window.start : window.until]
    reply = read_collected_artifacts(stream, request, receipt)
    require(
        isinstance(reply, ArtifactPage)
        and reply.head == len(journal.entries)
        and reply.entries == group
        and window == _terminal_window(group),
        "Terminal artifact range differs from the sealed inventory",
    )
    artifacts.verify_stream(group, stream)
    return sum(entry.descriptor.size for entry in group)


async def _capture_transfer(
    environment: Environment,
    resource: Resource,
    request: CollectRequest,
    target: Path,
    journal: ClosedJournal | None = None,
) -> None:
    with tempfile.TemporaryDirectory(prefix=".terminal-", dir=target.parent.parent) as work:
        directory = Path(work) / "output"
        directory.mkdir(mode=0o700)
        async with environment.collect(resource, request) as output:
            if journal is None:
                payload = read_collect_header(output.stream, CLOSED_JOURNAL_BYTES)
                require(not output.stream.read(1), "Unexpected data after the closed journal")
                _check_journal(
                    decode_collect(ClosedJournal, payload, CLOSED_JOURNAL_BYTES), request
                )
            else:
                _verify_terminal_page(output.stream, request, output.receipt, journal)
            output.retain(directory / COLLECT_OUTPUT)
            transfer = _RetainedTransfer(
                request=request,
                receipt=output.receipt,
                parent_identity=_directory_identity(directory),
                file_identity=_file_identity(os.fstat(output.stream.fileno())),
            )
            atomic_json(directory / _COLLECT_DESCRIPTOR, transfer.model_dump(mode="json"))
            require(not os.path.lexists(target), "Private transfer target already exists")
            time_left()
            directory.rename(target)


@dataclass(frozen=True)
class _TailItem:
    directory: Path
    until: int
    size: int
    offset: int
    identity: _FileIdentity


def _retained_window(
    request: CollectRequest, capture: _ClosureCapture, start: int
) -> ArtifactRange:
    closure = capture.request
    window = request.window
    require(
        request.purpose == "artifacts"
        and request.seal == capture.seal
        and window is not None
        and window.start == start
        and (request.source, request.profile_id, request.collection, request.result)
        == (closure.source, closure.profile_id, closure.collection, closure.result),
        "Retained terminal artifact belongs to another ordinal or attempt",
    )
    assert window is not None
    return window


def _tail_item(
    directory: Path,
    capture: _ClosureCapture,
    journal: ClosedJournal,
    start: int,
    transfer: _RetainedTransfer,
) -> _TailItem:
    window = _retained_window(transfer.request, capture, start)
    with _read_retained_file(directory, transfer) as file:
        size = _verify_terminal_page(file, transfer.request, transfer.receipt, journal)
        return _TailItem(directory, window.until, size, file.tell(), transfer.file_identity)


class _ArtifactTail(RawIOBase):
    """A seek-to-start stream retaining one verified descriptor at a time."""

    def __init__(self, items: tuple[_TailItem, ...]):
        super().__init__()
        self.items = items
        self.index = 0
        self.position = 0
        self.remaining = 0
        self.file: BinaryIO | None = None
        self.files = ExitStack()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        require(offset == 0 and whence == os.SEEK_SET, "Unsupported terminal tail seek")
        self.files.close()
        self.index = self.position = self.remaining = 0
        self.file = None
        return 0

    def read(self, size: int = -1, /) -> bytes:
        require(0 <= size <= ARTIFACT_CHUNK_BYTES, "Unsupported terminal tail read size")
        if size == 0:
            return b""
        while self.remaining == 0:
            self.files.close()
            self.file = None
            if self.index == len(self.items):
                return b""
            item = self.items[self.index]
            self.index += 1
            self.remaining = item.size
            self.file = self.files.enter_context(_open_private(item.directory, COLLECT_OUTPUT))
            require(
                _file_identity(os.fstat(self.file.fileno())) == item.identity,
                "Verified terminal artifact was replaced",
            )
            self.file.seek(item.offset)
        assert self.file is not None
        chunk = self.file.read(min(size, self.remaining))
        require(chunk, "Terminal artifact ended before its expected length")
        self.remaining -= len(chunk)
        self.position += len(chunk)
        return chunk

    def close(self) -> None:
        self.files.close()
        super().close()


@dataclass(frozen=True)
class ClosureInput:
    journal: ClosedJournal
    checkpoint: ArtifactCheckpoint
    tail: BinaryIO | None
    terminal_input_id: str | None = None


def has_complete_closure(root: Path, run: Run) -> bool:
    """A descriptor's presence asks for verification, including unsafe replacements."""
    directory = run_directory(root, run.id) / _TERMINAL_INPUT
    if directory.is_symlink():
        return True
    path = directory / _COMPLETE
    return path.exists() or path.is_symlink()


def _terminal_inventory(
    directory: Path,
    capture: _ClosureCapture,
    complete: _MarkerIdentity,
) -> tuple[tuple[_TerminalTransfer, ...], str]:
    parent = _directory_identity(directory)
    actual = _private_names(directory, CLOSED_JOURNAL_MEMBERS + 3)
    required = {_CAPTURE, _COMPLETE, "journal"}
    require(required <= actual, "Unexpected private closure files")
    recorded, capture_marker = _read_marker(directory, _CAPTURE, _ClosureCapture)
    require(recorded == capture, "Private closure completion descriptor differs")
    # Markers survive release, including after the last body has been removed.
    retained = []
    start = capture.staged
    for _ in range(len(actual) - len(required)):
        name = f"artifact-{start}"
        require(name in actual, "Unexpected private closure files")
        transfer = _terminal_transfer(directory / name)
        start = _retained_window(transfer.descriptor.request, capture, start).until
        retained.append(transfer)
    # The journal is last so any interrupted release can still open it.
    retained.append(_terminal_transfer(directory / "journal"))
    transfers = tuple(retained)
    terminal_input_id = graph_identity(
        [
            "terminal-input-v1",
            list(parent),
            [_CAPTURE, list(capture_marker[0]), capture_marker[1]],
            [_COMPLETE, list(complete[0]), complete[1]],
            [
                [
                    f"{item.payload.path.parent.name}/{COLLECT_OUTPUT}",
                    list(item.marker[0]),
                    item.marker[1],
                    list(item.payload.parent_identity),
                    list(item.payload.file_identity),
                ]
                for item in transfers
            ],
        ]
    )
    return transfers, terminal_input_id


def _check_captured_journal(capture: _ClosureCapture, journal: ClosedJournal) -> None:
    require(
        journal.seal == capture.seal
        and graph_identity(journal.model_dump(mode="json")) == capture.journal_identity,
        "Private closure journal, ordinal inventory or Review cut changed",
    )


@contextmanager
def open_verified_closure(root: Path, run: Run) -> Iterator[ClosureInput]:
    run = Registry(root).get(run.id)
    require(run.observer_pending is None, "Runtime transfer retirement is unproved")
    directory = run_directory(root, run.id) / _TERMINAL_INPUT
    capture, complete = _read_marker(directory, _COMPLETE, _ClosureCapture)
    checkpoint = _validate_capture(root, run, capture, complete=True)
    if checkpoint.placement.same_file:
        journal = _read_journal(root, directory / "journal", capture.request, checkpoint)
        _check_captured_journal(capture, journal)
        require(
            _private_names(directory, 2) == {_CAPTURE, _COMPLETE},
            "Unexpected private closure files",
        )
        require(
            _read_private(directory, _CAPTURE, _ClosureCapture, COLLECT_HEADER_BYTES) == capture,
            "Private closure completion descriptor differs",
        )
        yield ClosureInput(journal, checkpoint, None)
        return
    transfers, terminal_input_id = _terminal_inventory(directory, capture, complete)
    require(all(item.present for item in transfers), "Private collect output is missing")
    journal = _transferred_journal(directory / "journal", capture.request, transfers[-1].descriptor)
    _check_journal(journal, capture.request)
    _verify_closed_prefix(root, checkpoint, journal)
    _check_captured_journal(capture, journal)
    items = []
    start = capture.staged
    for transfer in transfers[:-1]:
        item = _tail_item(
            transfer.payload.path.parent, capture, journal, start, transfer.descriptor
        )
        items.append(item)
        start = item.until
    require(start == len(journal.entries), "Unexpected private closure files")
    with _ArtifactTail(tuple(items)) as tail:
        yield ClosureInput(journal, checkpoint, cast(BinaryIO, tail), terminal_input_id)


def terminal_payloads_for_release(root: Path, run: Run) -> tuple[TerminalPayload, ...]:
    """Verify the ordered remaining scratch bodies against the permanent accepted result."""
    if run.terminal_input_id is None:
        return ()
    require(
        run.result_id is not None and not run.lost_resource,
        "Terminal scratch has no separate accepted result",
    )
    directory = run_directory(root, run.id) / _TERMINAL_INPUT
    capture, complete = _read_marker(directory, _COMPLETE, _ClosureCapture)
    placement = ArtifactPlacement(capture.control_file, capture.source_file)
    require(
        not placement.same_file
        and placement.control == artifact_file(workflow_db.database_path(root, control=True)),
        "Terminal scratch storage placement differs",
    )
    transfers, identity = _terminal_inventory(directory, capture, complete)
    require(identity == run.terminal_input_id, "Accepted terminal scratch identity differs")
    first = next((index for index, item in enumerate(transfers) if item.present), len(transfers))
    suffix = transfers[first:]
    require(all(item.present for item in suffix), "Terminal scratch deletion is out of order")
    journal = None
    if suffix:
        journal = _transferred_journal(
            directory / "journal", capture.request, transfers[-1].descriptor
        )
        _check_captured_journal(capture, journal)
    receipt = ready_result(root, run.id, result_id=run.result_id, observed=run, journal=journal)
    require(
        receipt is not None and isinstance(receipt.evidence, JournalEvidence),
        "Terminal scratch lacks a verified accepted journal",
    )
    return tuple(item.payload for item in suffix)


async def prepare_closure(
    root: Path,
    run: Run,
    environment: Environment,
    resource: Resource,
    *,
    view: ObservationView | None = None,
) -> None:
    """Verify and retain one private closure without accepting or releasing its source."""
    run = Registry(root).get(run.id)
    require(run.observer_pending is None, "Runtime transfer retirement is unproved")
    require(
        run.result is not None and run.journal is not None and not run.lost_resource,
        "Terminal journal needs its bound resource",
    )
    directory = run_directory(root, run.id) / _TERMINAL_INPUT
    if (directory / _COMPLETE).exists():
        with open_verified_closure(root, run):
            return
    protected_directory(environment.directory, os.geteuid(), 0o077)
    directory.mkdir(mode=0o700, exist_ok=True)
    protected_directory(directory, os.geteuid(), 0o077)
    request = environment.collection_request(resource, result=run.result)
    if view is None:
        with probe_deadline(time.monotonic() + LIVE_COLLECT_SECONDS):
            view = await asyncio.to_thread(environment.observe, resource, terminal=True)
    cessation = _cessation_evidence(view)
    _check_cessation(run, request, cessation)
    checkpoint = Registry(root).artifact_checkpoint(request.source)
    local_process = (
        _same_file_cessation(environment.directory, cessation)
        if checkpoint.placement.same_file
        else None
    )
    journal_path = directory / "journal"
    if not checkpoint.placement.same_file:
        if journal_path.exists():
            retained = _read_retained(journal_path)
            candidate = retained.request
            require(
                candidate == request.model_copy(update={"request_id": candidate.request_id}),
                "Existing closure is for another attempt",
            )
            request = candidate
        else:
            await _capture_transfer(environment, resource, request, journal_path)
    elif (directory / _CAPTURE).exists():
        previous = _read_private(directory, _CAPTURE, _ClosureCapture, COLLECT_HEADER_BYTES)
        require(
            previous.request
            == request.model_copy(update={"request_id": previous.request.request_id}),
            "Existing same-file closure is for another attempt",
        )
        request = previous.request
    journal = _read_journal(root, journal_path, request, checkpoint)
    checkout = Path(request.source.resource_id).lstat() if run.mode == "worktree" else None
    require(checkout is None or stat.S_ISDIR(checkout.st_mode), "Unsafe Runtime checkout")
    capture = _ClosureCapture(
        request=request,
        cessation=cessation,
        control_file=checkpoint.placement.control,
        source_file=checkpoint.placement.source,
        checkout=(checkout.st_dev, checkout.st_ino) if checkout is not None else None,
        staged=checkpoint.next_artifact,
        next_fact=checkpoint.fact.next_fact,
        seal=journal.seal,
        journal_identity=graph_identity(journal.model_dump(mode="json")),
        local_process=local_process,
    )
    if (directory / _CAPTURE).exists():
        previous = _read_private(directory, _CAPTURE, _ClosureCapture, COLLECT_HEADER_BYTES)
        _validate_capture(root, run, previous)
        require(previous == capture, "Retry closure evidence changed")
    else:
        atomic_json(directory / _CAPTURE, capture.model_dump(mode="json"))
    retained_names = {_CAPTURE}
    if not checkpoint.placement.same_file:
        retained_names.add("journal")
        with workflow_db.read_only(), workflow_db.database(root, control=True) as db:
            sqlite_limit = db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
        start = checkpoint.next_artifact
        while start < len(journal.entries):
            target = directory / f"artifact-{start}"
            retained_names.add(target.name)
            if not target.exists():
                group = _terminal_group(journal.entries, start)
                window = _terminal_window(group)
                transfer_bytes = (window.byte_limit + COLLECT_HEADER_BYTES + 4) * (
                    2 if isinstance(resource, Container) else 1
                )
                require(
                    all(entry.descriptor.size <= sqlite_limit for entry in group)
                    and transfer_bytes <= shutil.disk_usage(directory).free,
                    "Terminal artifact exceeds destination SQLite or private transfer capacity",
                )
                artifact_request = environment.collection_request(
                    resource, window=window, result=run.result, seal=journal.seal
                )
                await _capture_transfer(environment, resource, artifact_request, target, journal)
            # Resume from the saved range, including singleton transfers from earlier versions.
            start = _tail_item(target, capture, journal, start, _read_retained(target)).until
    current = Registry(root).get(run.id)
    _validate_capture(root, current, capture)
    require(
        _private_names(directory, len(retained_names)) == retained_names,
        "Unexpected files before private closure completion",
    )
    atomic_json(directory / _COMPLETE, capture.model_dump(mode="json"))
    with open_verified_closure(root, current):
        pass


def capture_terminal_git(
    root: Path,
    run: Run,
    environment: Environment,
    resource: Resource,
    directory: Path,
    *,
    base_only: bool,
) -> GitArchive:
    """Preserve G's exact scope while staging the separately verified Git input for I."""
    require(run.result is not None and run.base is not None, "Terminal Git lacks its bound result")
    assert run.result is not None and run.base is not None
    docker = None
    sandbox = None
    if isinstance(resource, Container):
        assert environment.engine is not None
        docker = (environment.engine, resource)
    elif isinstance(resource, SandboxResource):
        assert environment.sandbox is not None
        sandbox = (environment.sandbox, resource)
    scope, excluded = _git_scope(run, base_only=base_only)
    private = _private_start(run)
    return capture_git(
        resource if isinstance(resource, Path) else root,
        run.id,
        run.base.commit,
        run.result.accepted_sha,
        directory,
        docker=docker,
        docker_scratch=environment.directory
        if docker is not None and environment.managed
        else None,
        sandbox=sandbox,
        sandbox_runtime_sha256=(
            approval.runtime_sha256 if (approval := run.sandbox_approval) else None
        ),
        scope=scope,
        excluded=excluded,
        private_base=PrivateGitBase(private.original_head, private.start_tree) if private else None,
    )


def _git_scope(run: Run, *, base_only: bool) -> tuple[tuple[str, ...] | None, frozenset[str]]:
    authority = run.terminal_authority
    scope = (
        ()
        if base_only
        else (tuple(sorted(owned_outputs(run.intake.graph))) if run.intake is not None else None)
    )
    return scope, frozenset(authority.excluded) | frozenset(
        item.path for item in authority.supplemental
    )


def _verify_receipt_git(root: Path, run: Run, git: ReceiptGitEvidence, *, base_only: bool) -> None:
    if not isinstance(git, ReceiptGit):
        return
    require(run.base is not None and run.base.commit == git.base, "Receipt Git base changed")
    assert run.result is not None
    private = _private_start(run)
    base_tree = verify_owner_git_base(
        root, git.base, tree_sha=private.start_tree if private else None
    )
    require(not base_only or git.tree == base_tree, "Before-start Git tree differs from the base")
    scope, excluded = _git_scope(run, base_only=base_only)
    verify_retained_git(
        root,
        run.id,
        RetainedGit(
            git.base,
            base_tree,
            git.head,
            git.tree,
            run.result.accepted_sha,
            PrivateGitBase(private.original_head, private.start_tree) if private else None,
        ),
        scope=scope,
        excluded=excluded,
    )


def _prepare_receipt_git(
    root: Path,
    run: Run,
    environment: Environment | None,
    resource: Resource | None,
    *,
    base_only: bool,
) -> ReceiptGitEvidence:
    directory = run_directory(root, run.id) / "terminal-git"
    key = "proof.json"
    descriptor = directory / key
    if descriptor.exists() or descriptor.is_symlink():
        git = _read_private(directory, key, ReceiptGit, COLLECT_HEADER_BYTES)
        _verify_receipt_git(root, run, git, base_only=base_only)
        return git
    assert run.result is not None
    if run.lost_resource or run.base is None or run.prepared_at is None:
        return AbsentGit(reason="No verified Git result was produced")
    accepted = run.result.accepted_sha
    scope, excluded = _git_scope(run, base_only=base_only)
    if resource is None and accepted is None and not base_only:
        require(run.resource_id is None, "Exact retained Git recovery evidence is missing")
        return AbsentGit(reason="No checkout was prepared")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    protected_directory(directory, os.geteuid(), 0o077)
    if isinstance(resource, Path) or resource is None:
        # Linked Worktree commits may already be present in the owner object store.
        private = _private_start(run)
        retained = retain_local_git(
            root,
            run.id,
            resource if resource is not None else root,
            run.base.commit,
            accepted,
            scope=scope,
            excluded=excluded,
            private_base=PrivateGitBase(private.original_head, private.start_tree)
            if private
            else None,
        )
    else:
        require(environment is not None, "Git transport lacks its original environment")
        assert environment is not None
        with tempfile.TemporaryDirectory(prefix=".terminal-git-", dir=directory) as work:
            path = Path(work)
            evidence = capture_terminal_git(
                root, run, environment, resource, path, base_only=base_only
            )
            retained = retain_git_bundle(
                root,
                run.id,
                path / BUNDLE_NAME,
                evidence,
                base_sha=run.base.commit,
                accepted_sha=accepted,
                scope=scope,
                excluded=excluded,
            )
    git = ReceiptGit(
        kind="accepted" if accepted is not None else "recovery",
        base=retained.base_sha,
        head=retained.result_sha,
        tree=retained.tree_sha,
    )
    _verify_receipt_git(root, run, git, base_only=base_only)
    atomic_json(descriptor, git.model_dump(mode="json"))
    return git


def _receipt_reviews(root: Path, journal: ClosedJournal) -> tuple[ReceiptReview, ...]:
    requests, _ = evidence_requests(isolated_run_history.closed_state(journal))
    if requests:
        with review_db.database(root, create=True) as target:
            target.execute("BEGIN IMMEDIATE")
            isolated_run_history.verify_closed_review(journal, target)
    return tuple(
        ReceiptReview(review_id=child, cut_id=journal.review_cuts[child], reports=request.reports)
        for child, request in sorted(requests.items())
    )


def has_retained_git(root: Path, run: Run) -> bool:
    directory = run_directory(root, run.id) / "terminal-git"
    if directory.is_symlink():
        return True
    descriptor = directory / "proof.json"
    return descriptor.exists() or descriptor.is_symlink()


def _verify_receipt_reviews(root: Path, state: State, reviews: tuple[ReceiptReview, ...]) -> None:
    requests, _ = evidence_requests(state)
    require(
        requests.keys() == {review.review_id for review in reviews},
        "Receipt is missing exact linked Review cuts",
    )
    if reviews:
        with review_db.database(root) as db:
            db.execute("BEGIN")
            for review in reviews:
                expected = requests[review.review_id]
                require(review.reports == expected.reports, "Receipt Review reports differ")
                review_db.read_cut(db, review.review_id, review.cut_id, expected)


def _journal_receipt(journal: ClosedJournal) -> tuple[JournalEvidence, tuple[CheckEvidence, ...]]:
    state = isolated_run_history.closed_state(journal)
    documents = isolated_run_history.verify_closed_journal(journal)
    checks = _journal_checks(
        state,
        {entry.descriptor.path: entry.descriptor for entry in journal.entries},
        documents,
        journal.result,
    )
    packet, lessons = graph_state.ClosedRows(
        list(journal.packets),
        list(journal.searches),
        list(journal.hits),
        list(journal.search_evidence),
        list(journal.applications),
    ).digests()
    return JournalEvidence(
        seal=journal.seal,
        inventory_digest=isolated_run_history.inventory_identity(journal),
        packet_digest=packet,
        lessons_digest=lessons,
        teacher_seed_id=state.get("teacher_seed_id"),
    ), checks


def ready_result(
    root: Path,
    run_id: str,
    *,
    result_id: str | None = None,
    journal: ClosedJournal | None = None,
    observed: Run | None = None,
    teacher_event_id: str | None = None,
) -> ResultReceipt | None:
    """Reopen the committed owner result, including exact retained Git and Review."""
    with workflow_db.read_only(), workflow_db.database(root, control=True) as db:
        db.execute("BEGIN")
        run = _require_run(db, run_id)
        if run.result_id is None:
            require(result_id is None, "Expected result receipt is missing")
            return None
        receipt = bound_result(db, run, run.result_id if result_id is None else result_id)
        owner = receipt.owner
        if observed is not None:
            _check_replay_authority(db, run, observed)
        state = None
        if isinstance(receipt.evidence, JournalEvidence):
            require(
                db.execute("SELECT 1 FROM closed_runs WHERE run_id=?", (run_id,)).fetchone(),
                "Accepted history is unavailable",
            )
            isolated_run_history.check_source_metadata(db, run_id)
            item, evidence, checks = read_closed_journal(db, run_id, receipt.result)
            require(
                (evidence, checks) == (receipt.evidence, receipt.checks),
                "Accepted journal differs from its receipt",
            )
            state = item.state
            verify_accepted_facts(
                db,
                run.id,
                (
                    project_ledger_fact(run.id, index, event)
                    for index, event in enumerate(state["events"])
                ),
            )
            if journal is not None:
                require(run.resource_id is not None, "Accepted journal has no bound Runtime source")
                assert run.resource_id is not None
                expected = FactSource(
                    address=RunAddress(factory_id=owner.controller_id, run_id=run.id),
                    resource_id=run.resource_id,
                    start_attempt_id=run.start_attempt_id,
                    generation=run.result_generation,
                )
                require(
                    journal.source == expected
                    and journal.profile_id == run.profile_id
                    and journal.collection == run.collection
                    and journal.result == receipt.result
                    and journal.seal == item.seal
                    and journal.entries == artifacts.closed_entries(db, run.id)
                    and journal.review_cuts
                    == {review.review_id: review.cut_id for review in receipt.reviews}
                    and isolated_run_history.closed_state(journal) == state,
                    "Result was already accepted with different closure evidence",
                )
                require(
                    _journal_receipt(journal) == (evidence, checks),
                    "Result was already accepted with different journal facts",
                )
        elif isinstance(receipt.evidence, LostEvidence):
            require(_loss_proof(db, run) == receipt.evidence.proof, "Private loss proof changed")
        else:
            _require_before_start(db, run)
        require(journal is None or state is not None, "Result has no accepted closed journal")
        if teacher_event_id is not None:
            require(
                run.finished_at is not None
                and not run.reserved
                and state is not None
                and state.get("final_teacher_event") == teacher_event_id,
                "Teacher requires its verified accepted result and released reservation",
            )
        if receipt.diagnostic_id is not None:
            graph_documents.read(db, "run-diagnostic", receipt.diagnostic_id)
    if state is not None or isinstance(receipt.git, ReceiptGit):
        _require_current_profile(root, run)
    if state is not None:
        _verify_receipt_reviews(root, state, receipt.reviews)
    _verify_receipt_git(
        root, run, receipt.git, base_only=_base_only(receipt.result, receipt.evidence)
    )
    return receipt


def _require_current_profile(root: Path, run: Run) -> None:
    config = load_config(control_config_path(root, run.config_path))
    require(
        config["_project"]["data"]["id"] == run.profile_id,
        "Controlling project profile changed after submission",
    )


def verify_predecessor(root: Path, candidate: Run) -> None:
    if candidate.predecessor is None:
        return
    require(
        candidate.base is not None and candidate.predecessor_result_id is not None,
        "Predecessor was not pinned to an accepted result receipt",
    )
    assert candidate.base is not None and candidate.predecessor_result_id is not None
    receipt = ready_result(root, candidate.predecessor, result_id=candidate.predecessor_result_id)
    require(
        receipt is not None
        and receipt.result.outcome == "completed"
        and isinstance(receipt.git, ReceiptGit)
        and receipt.git.kind == "accepted"
        and receipt.private_start is None
        and receipt.git.head == receipt.result.accepted_sha == candidate.base.commit,
        "Predecessor differs from the verified public base",
    )
    Registry(root).require_public_base(candidate.base.commit)


def _base_only(result: Result, evidence: ReceiptEvidence) -> bool:
    return result.outcome == "cancelled" and isinstance(evidence, BeforeStartEvidence)


def _verify_prestart(run: Run, view: ObservationView | None, factory_id: str) -> None:
    require(
        run.journal is None and not run.start_confirmed and run.started_at is None,
        "Terminal journal is missing or writer cessation is unproved",
    )
    if not run.start_requested:
        return
    require(
        run.stop_applied
        and view is not None
        and view.run_id == run.id
        and view.process == "unstarted"
        and view.stop_applied
        and view.start_receipt is None
        and view.journal is None
        and not view.active_commands
        and not view.worker_requests
        and not view.worker_confirmations_pending
        and not view.worker_evidence,
        "Runtime start and cessation are unproved",
    )
    assert view is not None
    scope = view.worker_scope
    if run.start_attempt_id is not None or scope is not None:
        require(
            scope is not None
            and (
                scope.address.factory_id,
                scope.address.run_id,
                scope.resource_id,
                scope.start_attempt_id,
            )
            == (factory_id, run.id, run.resource_id, run.start_attempt_id),
            "Pre-start proof belongs to another Runtime",
        )


def _fixed_waits(registry: Registry, run: Run) -> ReceiptWaits:
    workers = registry.worker_waits(run.id)
    for dispatch, spans in run.provider_waits.items():
        workers[dispatch] = (*workers.get(dispatch, ()), *spans)
    return ReceiptWaits(
        run_intervals=tuple(span for span in run.waits if span.reason != "provider"),
        worker_intervals_by_dispatch=workers,
    )


def accept_result(
    root: Path,
    run: Run,
    prepared: ClosureInput | None,
    environment: Environment | None,
    resource: Resource | None,
    *,
    prestart: ObservationView | None = None,
) -> ResultReceipt:
    """Verify external custody, accept once, and revalidate before acknowledging."""
    registry = Registry(root)
    journal = prepared.journal if prepared is not None else None
    if (existing := ready_result(root, run.id, journal=journal, observed=run)) is not None:
        require(existing.result == run.result, "Result was already accepted with different content")
        return existing
    require(
        run.result is not None and run.observer_pending is None,
        "Archive lacks a result or has an unretired observation",
    )
    assert run.result is not None
    control_file = artifact_file(workflow_db.database_path(root, control=True))
    require(control_file is not None, "Terminal Control store is unavailable")
    assert control_file is not None
    owner, accepted = registry.receipt_authority(
        run.model_copy(update={"result_generation": journal.source.generation})
        if journal is not None
        else run
    )
    if journal is not None or (
        run.prepared_at is not None and run.base is not None and not run.lost_resource
    ):
        _require_current_profile(root, run)
    evidence: ReceiptEvidence
    reviews: tuple[ReceiptReview, ...] = ()
    checks: tuple[CheckEvidence, ...] = ()
    missing: tuple[ReceiptGap, ...] = ()
    if journal is not None:
        evidence, checks = _journal_receipt(journal)
    elif run.lost_resource:
        proof = registry.loss_proof(run)
        status = run.journal_status
        evidence = LostEvidence(
            last_confirmed_status=LastConfirmedStatus(
                revision=status.revision, status=status.status, nodes=status.nodes
            )
            if status is not None
            else None,
            proof=proof,
        )
        missing = tuple(
            ReceiptGap(kind=kind, reason=proof.reason) for kind in ("journal", "git", "events")
        )
    else:
        _verify_prestart(run, prestart, owner.controller_id)
        registry.check_before_start(run)
        evidence = BeforeStartEvidence(
            proof=BeforeStartProof(
                authority_id=graph_identity(
                    [
                        owner.model_dump(mode="json"),
                        accepted.model_dump(mode="json"),
                        "before-start",
                    ]
                ),
                preparation=tuple(graph_identity(phase) for phase in run.worktree_setup),
            )
        )
        missing = (ReceiptGap(kind="journal", reason="Workflow was not started"),)
    git = _prepare_receipt_git(
        root, run, environment, resource, base_only=_base_only(run.result, evidence)
    )
    if journal is not None:
        reviews = _receipt_reviews(root, journal)
    diagnostic = None
    directory = run_directory(root, run.id)
    path = directory / LOG_NAME
    if path.exists() or path.is_symlink():
        with _open_private(directory, LOG_NAME, forbidden_mode=0o022) as source:
            log = decode_collect(
                CommandLog, source.read(COLLECT_HEADER_BYTES + 1), COLLECT_HEADER_BYTES
            )
        require(log.run_id == run.id, "Command diagnostic belongs to another run")
        diagnostic = log.model_dump(mode="json")
    receipt = ResultReceipt(
        owner=owner,
        input=accepted,
        result=run.result,
        evidence=evidence,
        checks=checks,
        reviews=reviews,
        git=git,
        private_start=_private_start(run),
        waits=_fixed_waits(registry, run),
        missing=missing,
        diagnostic_id=graph_identity(["run-diagnostic", diagnostic]) if diagnostic else None,
    )

    def write_journal(db: sqlite3.Connection, current: Run) -> None:
        assert journal is not None and prepared is not None
        require(
            journal.source == prepared.checkpoint.fact.source
            and (prepared.tail is None) == prepared.checkpoint.placement.same_file,
            "Closed journal has the wrong source or storage placement",
        )
        # Only the first publication transaction samples the current host policy.
        allowed = bool(
            current.collection
            and current.collection.allowed
            and journal.source_collection
            and workflow_db.host_collection(root, current.config_path)
        )
        isolated_run_history.accept_closed_journal(
            db, root, current, journal, prepared.tail, allowed=allowed
        )

    outcome = (
        "lost"
        if run.target is not None and run.lost_resource
        else "opensandbox"
        if run.target is not None and run.resource_id is not None
        else "docker"
        if run.mode == "container" and run.target is None and run.resource_id is not None
        else "retained"
    )
    key = registry.accept_result(
        run,
        receipt,
        outcome,
        control_file=control_file,
        expected=prepared.checkpoint if prepared is not None else None,
        facts=closed_facts(journal) if journal is not None else (),
        write_journal=write_journal if journal is not None else None,
        diagnostic=diagnostic,
        terminal_input_id=prepared.terminal_input_id if prepared is not None else None,
    )
    verified = ready_result(root, run.id, result_id=key)
    require(verified is not None, "Committed result receipt disappeared")
    assert verified is not None
    return verified


def _artifact_view(item: Descriptor) -> RunArtifact:
    return RunArtifact(
        path=item.path,
        kind=item.kind,
        bytes=item.size,
        sha256=item.sha256,
        node_id=item.node_id,
        dispatch_id=item.dispatch_id,
    )


def list_artifacts(root: Path, run: str, project: str, controller: str) -> list[RunArtifact]:
    with accepted_inventory(root, run, project, controller) as (_, inventory):
        return [_artifact_view(item) for item in inventory.descriptors.values()]


def read_report(
    root: Path, run: str, project: str, controller: str, node: str, dispatch: str
) -> RunReport:
    with accepted_inventory(root, run, project, controller) as (db, inventory):
        ref = report_history.historical_reference(inventory.state, node, dispatch)
        item = inventory.descriptors.get(ref["path"])
        require(
            item is not None
            and (item.kind, item.node_id, item.dispatch_id, item.sha256)
            == ("report", node, dispatch, ref["sha256"])
            and item.document_id is not None,
            "Report inventory does not match the exact dispatch",
        )
        assert item is not None and item.document_id is not None
        item.validate(run)
        original = graph_documents.read(db, item.kind, item.document_id)
        data = artifacts.read(db, run, item.path, item.sha256)
        body = report_history.verify_document(ref, data, original)
        return {**_artifact_view(item), **body}


def export_artifact(
    root: Path, run: str, project: str, controller: str, path: str, output: Path
) -> RunArtifact:
    with accepted_inventory(root, run, project, controller) as (db, inventory):
        item = inventory.descriptors.get(path)
        require(item is not None, "Unknown logical artifact path for this run")
        assert item is not None
        item.validate(run)
        export_member(db, run, item.path, item.sha256, output)
        return _artifact_view(item)


def read_log(root: Path, run: Run, controller: str) -> dict[str, object]:
    if run.result_id is None:
        require(run.diagnostic is not None, "Run has no command diagnostic")
        diagnostic = RunDiagnostic.model_validate(run.diagnostic)
        require(diagnostic.run_id == run.id, "Command diagnostic belongs to another run")
        return {
            **diagnostic.model_dump(mode="json"),
            "source": "host_checkpoint",
            "outcome": None,
        }
    with workflow_db.read_only(), workflow_db.database(root, control=True) as db:
        db.execute("BEGIN")
        current = _require_run(db, run.id)
        receipt = bound_result(db, current, run.result_id)
        require(receipt.owner.controller_id == controller, "Access denied")
        key = receipt.diagnostic_id
        require(key is not None, "Run has no accepted command diagnostic")
        assert key is not None
        log = CommandLog.model_validate(graph_documents.read(db, "run-diagnostic", key))
        require(log.run_id == run.id, "Command diagnostic belongs to another run")
        return {
            **log.summary(),
            "source": "result_receipt",
            "result_id": receipt.result_id,
            "diagnostic_id": key,
            "outcome": receipt.result.outcome,
        }


def retro_summary(root: Path, run_id: str) -> dict[str, object] | None:
    if not workflow_db.database_path(root).is_file():
        return None
    with workflow_db.read_only(), workflow_db.database(root) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT project_id FROM runs WHERE run_id=? AND origin='managed' AND sha256 IS NOT NULL",
            (run_id,),
        ).fetchone()
        if row is not None:
            receipt = operational_receipt(db, run_id, row[0])
        else:
            run = _find(db, run_id)
            if run is None or run.result_id is None:
                return None
            receipt = bound_result(db, run, run.result_id)
            if isinstance(receipt.evidence, LostEvidence):
                require(
                    _loss_proof(db, run) == receipt.evidence.proof, "Private loss proof changed"
                )
            else:
                require(
                    isinstance(receipt.evidence, BeforeStartEvidence),
                    "Accepted managed journal is unavailable",
                )
                _require_before_start(db, run)
    run_intervals = receipt.waits.run_intervals
    worker_intervals = receipt.waits.worker_intervals_by_dispatch
    return {
        "outcome": receipt.result.outcome,
        "waits": wait_totals(
            (*run_intervals, *(span for spans in worker_intervals.values() for span in spans))
        ),
        "run_waits": wait_totals(run_intervals),
        "worker_waits": {
            dispatch: wait_totals(intervals) for dispatch, intervals in worker_intervals.items()
        },
        "check_sources": {
            source: sum(check.origin == source for check in receipt.checks)
            for source in ("independent", "agent", "unknown")
        },
        "missing": tuple(gap.reason for gap in receipt.missing),
    }
