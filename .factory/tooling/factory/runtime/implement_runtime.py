"""Inputs for the explicitly bound worktree recovery pilot."""

import errno
import json
import os
import secrets
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from contextvars import copy_context
from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn, NotRequired, Protocol, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from factory.adapters.acpx_adapter import (
    ContextNotRetained,
    TransportRunner,
    prepare_prompt,
    run_operation,
    uses_continuing_session,
)
from factory.contracts.runs import AnswerCommand
from factory.database.provider import current_database
from factory.environment import settings, use_environment
from factory.isolated_runs.binding import mutation
from factory.review.report_versions import read_report, required_repair_paths
from factory.runtime import verifier
from factory.runtime.contracts import (
    Dispatch,
    Node,
    Nonblank,
    PilotQuestion,
    Report,
    ReportDraft,
    State,
    agent_key,
)
from factory.runtime.history import report_history
from factory.runtime.packets.content import packet_confirmed
from factory.runtime.scheduling import dispatch, escalation
from factory.runtime.scheduling.escalation import CorrectionRequest
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.scheduling.orchestrator_graph import repair_targets, stop_identity
from factory.runtime.scheduling.run_sessions import RunSessions, same_question_session
from factory.runtime.scheduling.run_sessions import question_is_current as question_is_current
from factory.runtime.state_io import parse_report
from factory.runtime.transitions import packets
from factory.runtime.transitions.checks import run_check
from factory.runtime.transport.evidence import accepted_prompt
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, graph_identity, lock, require, snapshot
from factory.runtime.workflow_graph import ancestors


@dataclass(frozen=True)
class AttemptAddress:
    run_id: str
    node_id: str
    dispatch_id: str
    operation_key: str
    handle: str | None
    generation: int


@dataclass(frozen=True)
class CessationObservation:
    address: AttemptAddress
    kind: str
    proof_id: str
    usage: dict[str, object] | None = None
    direct_requests: list[dict[str, object]] | None = None


class CessationObserver(Protocol):
    """Trusted adapter: return positive evidence only after verifying its source."""

    def observe(self, address: AttemptAddress) -> CessationObservation | None: ...


class PilotPromptAwaitingCessation(Exception):
    """A submitted report lets Runtime reconcile without an ACPX return."""


@dataclass(frozen=True)
class NonDeliveryEvidence:
    question_id: str
    command_id: str
    dispatch_id: str
    epoch: int
    receipt_hash: str
    proof_id: str


class NonDeliveryObserver(Protocol):
    """Trusted observation of a response proven not to have reached the session."""

    def observe(self, question: PilotQuestion) -> NonDeliveryEvidence | None: ...


def pilot_question_is_open(state: State, question_id: str, dispatch_id: str, epoch: int) -> bool:
    question = state.get("pilot_questions", {}).get(question_id)
    return (
        question is not None
        and (question["dispatch_id"], question["epoch"]) == (dispatch_id, epoch)
        and question["delivery"] == "open"
        and question_is_current(state, question)
    )


def open_pilot_question(
    ledger: Ledger,
    node_id: str,
    dispatch_id: str,
    text: str,
    *,
    final_failure: bool = False,
    worker_request_id: str | None = None,
) -> PilotQuestion:
    require(bool(text.strip()), "Question must not be blank")
    require(not final_failure, "Final failure requires a separate run-level owner question")
    with ledger.locked(wait=True):
        state = ledger.read()
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        agent = agent_key(node)
        attempt = state["nodes"][node_id]
        session = state["sessions"].get(agent)
        require(
            attempt.get("dispatch_id") == dispatch_id
            and attempt["status"] == "running"
            and session is not None
            and state["status"] == "active",
            "Question requires the current running session",
        )
        assert session is not None
        for question in state.get("pilot_questions", {}).values():
            if (
                worker_request_id is not None
                and question["dispatch_id"] == dispatch_id
                and question.get("worker_request_id") == worker_request_id
            ):
                require(
                    question["text"] == text and same_question_session(state, question),
                    "Question operation conflicts with its original request",
                )
                return question
            if (
                question["dispatch_id"] == dispatch_id
                and question["delivery"] in {"open", "saved", "unknown"}
                and question_is_current(state, question)
            ):
                require(
                    question["text"] == text
                    and question["final_failure"] == final_failure
                    and question.get("worker_request_id") == worker_request_id,
                    "Attempt already has a different open question",
                )
                return question
        question = PilotQuestion(
            id="question-" + uuid.uuid4().hex[:12],
            node_id=node_id,
            task_id=node["task"],
            dispatch_id=dispatch_id,
            agent_id=agent,
            epoch=state.get("epochs", {}).get(agent, 0),
            handle=session["handle"],
            text=text,
            opened_at=time.time(),
            final_failure=final_failure,
            delivery="open",
        )
        if worker_request_id is not None:
            question["worker_request_id"] = worker_request_id
        state.setdefault("pilot_questions", {})[question["id"]] = question
        ledger.save(
            state,
            "pilot_question",
            node=node_id,
            task=node["task"],
            dispatch_id=dispatch_id,
            request_id=question["id"],
        )
        return question


def record_pilot_answer(
    ledger: Ledger,
    question_id: str,
    command_id: str,
    text: str,
    authorize_failure: bool,
    dispatch_id: str,
    epoch: int,
) -> PilotQuestion:
    command = AnswerCommand(
        question_id=question_id,
        command_id=command_id,
        answer=text,
        authorize_failure=authorize_failure,
        dispatch_id=dispatch_id,
        epoch=epoch,
        state="recorded",
    )
    with ledger.locked(wait=True):
        return record_pilot_answer_locked(ledger, ledger.read(), command)


def record_pilot_answer_locked(
    ledger: Ledger, state: State, command: AnswerCommand
) -> PilotQuestion:
    """Apply the answer to the journal snapshot validated inside this write lock."""
    question_id, command_id = command.question_id, command.command_id
    text, authorize_failure = command.answer, command.authorize_failure
    dispatch_id, epoch = command.dispatch_id, command.epoch
    require(bool(text.strip()) and bool(command_id), "Answer and command identity are required")
    question = state.get("pilot_questions", {}).get(question_id)
    require(question is not None, "Unknown question")
    assert question is not None
    require(
        (question["dispatch_id"], question["epoch"]) == (dispatch_id, epoch),
        "Answer belongs to another attempt or generation",
    )
    if question.get("command_id") is not None:
        require(
            (question["command_id"], question.get("answer"), question.get("authorize_failure"))
            == (command_id, text, authorize_failure),
            "Question already has a different answer",
        )
        return question
    require(
        question["delivery"] == "open" and question_is_current(state, question),
        "Question is stale or closed",
    )
    require(
        not authorize_failure or question["final_failure"],
        "Question did not request final failure",
    )
    question["command_id"] = command_id
    question["answer"] = text
    question["authorize_failure"] = authorize_failure
    # A stopped task receives the decision in Ledger. There is no live
    # recipient and no transport acknowledgement to wait for.
    stopped_task = "waiting_generation" in question
    question["delivery"] = "accepted" if stopped_task else "saved"
    ledger.save(
        state,
        "pilot_task_answer_recorded" if stopped_task else "pilot_answer_recorded",
        node=question["node_id"],
        dispatch_id=question["dispatch_id"],
        request_id=command_id,
    )
    return question


def _require_worker_question(state: State, address: AttemptAddress, question_id: str) -> None:
    require(
        _state_address(state, address.node_id) == address,
        "Question no longer belongs to the current worker session",
    )
    question = state.get("pilot_questions", {}).get(question_id)
    require(
        question is not None
        and (
            question["node_id"],
            question["dispatch_id"],
            question.get("handle"),
            question["epoch"],
        )
        == (address.node_id, address.dispatch_id, address.handle, address.generation),
        "Answer belongs to another worker session",
    )


def issue_pilot_answer(
    ledger: Ledger, question_id: str, *, address: AttemptAddress | None = None
) -> tuple[PilotQuestion, str] | None:
    """Bind one tool response before exposing its answer and private proof path."""
    with ledger.locked(wait=True):
        state = ledger.read()
        if address is not None:
            _require_worker_question(state, address, question_id)
        question = state.get("pilot_questions", {}).get(question_id)
        require(question is not None, "Unknown question")
        assert question is not None
        require(
            "waiting_generation" not in question and question_is_current(state, question),
            "Question session is no longer current",
        )
        if question["delivery"] == "open":
            return None
        require(question["delivery"] == "saved", "Answer delivery requires reconciliation")
        token = secrets.token_urlsafe(32)
        fd, proof_path = tempfile.mkstemp(prefix=_answer_proof_prefix(question["dispatch_id"]))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as proof:
                proof.write(token)
            question["receipt_hash"] = sha256(token.encode()).hexdigest()
            question["receipt_path"] = proof_path
            question["delivery"] = "unknown"
            ledger.save(
                state,
                "pilot_answer_delivery_requested",
                node=question["node_id"],
                dispatch_id=question["dispatch_id"],
                request_id=question["command_id"],
            )
        except BaseException:
            Path(proof_path).unlink(missing_ok=True)
            raise
        return question.copy(), proof_path


def _answer_proof_prefix(dispatch_id: str) -> str:
    return "factory-answer-proof-" + sha256(dispatch_id.encode()).hexdigest()[:16] + "-"


def cleanup_cancelled_answer_proofs(state: State) -> None:
    """Unlink verified private proofs after cancellation without changing delivery history."""
    require(state["status"] == "cancelled", "Answer proof cleanup requires cancellation")
    for question in state.get("pilot_questions", {}).values():
        if not question.get("receipt_path") or not question.get("receipt_hash"):
            continue
        path = Path(question["receipt_path"])
        if path.parent != Path(tempfile.gettempdir()) or not path.name.startswith(
            _answer_proof_prefix(question["dispatch_id"])
        ):
            continue
        try:
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or (os.name == "posix" and info.st_uid != os.geteuid())
            ):
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(path, flags), "rb") as proof:
                opened = os.fstat(proof.fileno())
                if (
                    not os.path.samestat(info, opened)
                    or sha256(proof.read(256)).hexdigest() != question["receipt_hash"]
                ):
                    continue
            if os.path.samestat(opened, path.lstat()):
                path.unlink()
        except FileNotFoundError:
            continue


def acknowledge_pilot_answer(
    ledger: Ledger,
    node_id: str,
    question_id: str,
    command_id: str,
    dispatch_id: str,
    proof_path: str,
) -> PilotQuestion:
    with ledger.locked(wait=True):
        state = ledger.read()
        question = state.get("pilot_questions", {}).get(question_id)
        require(question is not None, "Unknown question")
        assert question is not None
        require(
            question["node_id"] == node_id
            and question.get("command_id") == command_id
            and question["dispatch_id"] == dispatch_id
            and question.get("receipt_path") == proof_path
            and "waiting_generation" not in question
            and same_question_session(state, question),
            "Answer acknowledgement does not match the original session",
        )
        path = Path(proof_path)
        require(
            path.parent == Path(tempfile.gettempdir())
            and path.name.startswith("factory-answer-proof-"),
            "Invalid answer proof path",
        )
        if question["delivery"] == "accepted":
            return question
        require(
            question["delivery"] == "unknown" and question_is_current(state, question),
            "Answer is not awaiting acknowledgement",
        )
        fd = os.open(proof_path, os.O_RDONLY)
        with os.fdopen(fd, "r", encoding="utf-8") as proof:
            info = os.fstat(proof.fileno())
            link = Path(proof_path).lstat()
            require(
                stat.S_ISREG(info.st_mode)
                and stat.S_ISREG(link.st_mode)
                and (info.st_dev, info.st_ino) == (link.st_dev, link.st_ino)
                and info.st_mode & 0o077 == 0,
                "Answer proof file is not private",
            )
            token = proof.read(256)
        require(
            question.get("receipt_hash") == sha256(token.encode()).hexdigest(),
            "Answer proof does not match",
        )
        question["delivery"] = "accepted"
        ledger.save(
            state,
            "pilot_answer_accepted",
            node=question["node_id"],
            dispatch_id=dispatch_id,
            request_id=command_id,
            evidence="worker-ack:" + question["receipt_hash"],
        )
        path.unlink(missing_ok=True)
        return question


def reconcile_pilot_nondelivery(
    ledger: Ledger, question_id: str, observer: NonDeliveryObserver
) -> bool:
    state = ledger.read()
    original = state.get("pilot_questions", {}).get(question_id)
    require(original is not None and original["delivery"] == "unknown", "No uncertain answer")
    assert original is not None
    evidence = observer.observe(original.copy())
    if evidence is None:
        return False
    with ledger.locked():
        state = ledger.read()
        current = state.get("pilot_questions", {}).get(question_id)
        require(
            current == original and current is not None and question_is_current(state, current),
            "Answer or original session changed during reconciliation",
        )
        assert current is not None
        require(
            (
                evidence.question_id,
                evidence.command_id,
                evidence.dispatch_id,
                evidence.epoch,
                evidence.receipt_hash,
            )
            == (
                question_id,
                current.get("command_id"),
                current["dispatch_id"],
                current["epoch"],
                current.get("receipt_hash"),
            )
            and bool(evidence.proof_id.strip()),
            "Non-delivery evidence belongs to another answer",
        )
        old_path = Path(current["receipt_path"])
        require(
            old_path.parent == Path(tempfile.gettempdir())
            and old_path.name.startswith("factory-answer-proof-"),
            "Invalid answer proof path",
        )
        current.pop("receipt_hash")
        current.pop("receipt_path")
        current["delivery"] = "saved"
        ledger.save(
            state,
            "pilot_answer_not_delivered",
            node=current["node_id"],
            dispatch_id=current["dispatch_id"],
            request_id=evidence.command_id,
            evidence=evidence.proof_id,
        )
        old_path.unlink(missing_ok=True)
        return True


def _macos_peer_uid(connection: socket.socket) -> int:
    if sys.platform != "darwin":
        raise ValueError("macOS socket peer credentials are unavailable")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    uid = ctypes.c_uint32()
    gid = ctypes.c_uint32()
    libc.getpeereid.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    libc.getpeereid.restype = ctypes.c_int
    if libc.getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise ValueError("macOS socket peer credentials are unavailable")
    return int(uid.value)


def _worker_peer_uid(connection: socket.socket, *, local: bool) -> int:
    if local and sys.platform == "darwin":
        return _macos_peer_uid(connection)
    from factory.isolated_runs.linux_supervisor import linux_peer_uid

    return linux_peer_uid(connection)


def default_cessation_observer(*, stop: bool = False) -> CessationObserver:
    """Select the bound platform observer explicitly; never guess from a bare PID."""
    from factory.isolated_runs.binding import control_directory, read_binding

    control = control_directory()
    if control is not None:
        binding = read_binding(control)
        return bound_cessation_observer(native_local=binding.native_local, stop=stop)
    return AcpxCessationObserver(stop=stop)


def bound_cessation_observer(*, native_local: bool, stop: bool = False) -> CessationObserver:
    if native_local:
        from factory.isolated_runs.macos_worker import MacosCessationObserver

        return MacosCessationObserver(stop=stop)
    return AcpxCessationObserver(stop=stop)


class AcpxCessationObserver:
    """Observe only an explicitly configured trusted Linux pilot supervisor."""

    def __init__(self, *, stop: bool = False) -> None:
        self.stop = stop

    def observe(self, address: AttemptAddress) -> CessationObservation | None:
        response = self._request("stop" if self.stop else "receipt", address)
        if not isinstance(response, dict) or not isinstance(response.get("proof_id"), str):
            return None
        kind = response.get("kind", "effects_stopped")
        if not isinstance(kind, str) or kind not in {"effects_stopped", "not_created"}:
            return None
        usage = response.get("usage")
        return CessationObservation(
            address, kind, response["proof_id"], usage if isinstance(usage, dict) else None
        )

    def release(self, address: AttemptAddress) -> bool:
        return self._request("release", address) == {"released": True}

    def _request(self, action: str, address: AttemptAddress) -> object:
        from factory.environment import settings
        from factory.isolated_runs.linux_supervisor import supervisor_request

        environment = settings()
        path = environment.get("FACTORY_LINUX_SUPERVISOR_SOCKET")
        uid = environment.get("FACTORY_LINUX_SUPERVISOR_UID")
        if sys.platform != "linux" or not path or not uid or address.handle is None:
            return None
        try:
            return supervisor_request(
                Path(path), int(uid), {"action": action, "attempt": asdict(address)}
            )
        except OSError, ValueError, KeyError:
            return None


class JournalUnstartedObserver:
    """Prove noncreation only before the first durable external-operation intent."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def observe(self, address: AttemptAddress) -> CessationObservation | None:
        state = self.ledger.read()
        attempt = state["nodes"][address.node_id]
        if (
            _attempt_address(self.ledger, address.node_id) != address
            or attempt["status"] not in {"unknown", "reserved"}
            or attempt.get("handle")
            or attempt.get("prompt_submitted")
            or any(
                event["event"] == "transport_requested"
                and event.get("dispatch_id") == address.dispatch_id
                and event.get("operation") in {"create", "prompt"}
                for event in state["events"]
            )
        ):
            return None
        proof = graph_identity(
            [address.run_id, address.node_id, address.dispatch_id, address.operation_key]
        )
        return CessationObservation(address, "not_created", f"journal-unstarted:{proof}")


def drive_pilot_attempt(
    ledger: Ledger,
    node_id: str,
    *,
    run: TransportRunner | None = None,
    pilot_tool: bool = False,
    managed_linux: bool = False,
) -> None:
    """Drive one attempt; an unproved prompt outcome is never resubmitted."""
    state = ledger.read()
    attempt = state["nodes"][node_id]
    if attempt["status"] in {"unknown", "blocked", "done"}:
        return
    if attempt["status"] == "pending":
        ticket = ledger.next_actions()["assignment_tickets"][node_id]
        ledger.claim(node_id, ticket=ticket)
        state = ledger.read()
        attempt = state["nodes"][node_id]
    dispatch_id = attempt["dispatch_id"]
    if attempt["status"] == "reserved":
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        agent_id = agent_key(node)
        named = RunSessions(state).acp_name(agent_id)
        bound = state["sessions"].get(agent_id)
        continuing = (
            run is None
            and not managed_linux
            and uses_continuing_session(state, node_id)
            and bound is not None
            and bound["handle"] == named
            and state.get("acp_created", {}).get(named) == "created"
        )
        requested = [
            event
            for event in state["events"]
            if event.get("dispatch_id") == dispatch_id and event.get("operation") == "create"
        ]
        if requested and not any(
            event["event"] == "transport_returned" and event.get("exit_code") == 0
            for event in requested
        ):
            ledger.unknown(
                node_id, "Session creation outcome is unknown", expected_dispatch=dispatch_id
            )
            return
        prepared = prepare_prompt(
            ledger, node_id, pilot_tool=pilot_tool, managed_linux=managed_linux
        )
        if not requested and not continuing:
            result = run_operation(
                ledger, node_id, "create", run=run, expected_dispatch=dispatch_id
            )
            if result["exit_code"] != 0:
                return
        shown = run_operation(ledger, node_id, "show", run=run, expected_dispatch=dispatch_id)
        if shown["exit_code"] != 0:
            ledger.unknown(node_id, "Session observation failed", expected_dispatch=dispatch_id)
            return
        try:
            record = json.loads(Path(shown["stdout"]).read_text(encoding="utf-8"))
        except OSError, ValueError:
            ledger.unknown(node_id, "Session observation is invalid", expected_dispatch=dispatch_id)
            return
        state = ledger.read()
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        agent = state["graph"]["agents"][agent_key(node)]
        profile = state["config"]["profiles"][agent["profile"]]
        model = state["config"]["models"][profile["model"]]["id"]
        if not (
            isinstance(record, dict)
            and not shown.get("stale")
            and shown.get("dispatch_id") == dispatch_id
            and record.get("name") == prepared["session"]
            and record.get("cwd") == str(ledger.root)
            and isinstance(record.get("acpx"), dict)
            and record["acpx"].get("current_model_id") == model
            and model
        ):
            ledger.unknown(
                node_id, "Session identity or model is unproved", expected_dispatch=dispatch_id
            )
            return
        ledger.bind(node_id, prepared["session"], model, expected_dispatch=dispatch_id)
        attempt = ledger.read()["nodes"][node_id]
    if attempt["status"] == "running":
        if attempt.get("prompt_submitted"):
            if _finish_report(ledger, node_id, dispatch_id):
                return
            ledger.unknown(
                node_id, "Prompt outcome needs reconciliation", expected_dispatch=dispatch_id
            )
            return
        result = run_operation(
            ledger,
            node_id,
            "prompt",
            run=run,
            expected_dispatch=dispatch_id,
            protected_transport=pilot_tool,
        )
        if result.get("packet_delivery") == "unconfirmed":
            # The named transport already recorded the held attempt and its reason.
            return
        if result["exit_code"] == 0 and not _finish_report(ledger, node_id, dispatch_id):
            current = ledger.read()["nodes"][node_id]
            reason = (
                "ACP transport returned without the worker's packet acknowledgement"
                if "packet_receipt" in current and not packet_confirmed(current)
                else "Worker result needs reconciliation"
            )
            ledger.unknown(node_id, reason, expected_dispatch=dispatch_id)


def _pilot_report_ready(state: State, address: AttemptAddress, *, require_ingress: bool) -> bool:
    attempt = state["nodes"][address.node_id]
    submission = attempt.get("submission")
    if (
        attempt.get("dispatch_id") != address.dispatch_id
        or submission is None
        or ("packet_receipt" in attempt and not packet_confirmed(attempt))
        or any(
            question["dispatch_id"] == address.dispatch_id
            and question["delivery"] in {"open", "saved", "unknown"}
            for question in state.get("pilot_questions", {}).values()
        )
    ):
        return False
    if not require_ingress and accepted_prompt(state, address.dispatch_id) is not None:
        return True
    return (
        address.handle is not None
        and submission.get("pilot_prompt")
        == {
            "operation_key": address.operation_key,
            "handle": address.handle,
            "generation": address.generation,
        }
        and not any(
            receipt["node_id"] == address.node_id
            for receipt in Ledger.active_commands(state).values()
        )
    )


def pilot_prompt_report_ready(ledger: Ledger, address: AttemptAddress) -> bool:
    """Check durable ingress evidence for the exact running prompt."""
    with ledger.locked(wait=True):
        return _attempt_address(ledger, address.node_id) == address and _pilot_report_ready(
            ledger.read(), address, require_ingress=True
        )


def _finish_report(ledger: Ledger, node_id: str, dispatch_id: str) -> bool:
    from factory.isolated_runs.binding import mutation

    with mutation(ledger.root):
        return finish_report_under_mutation(ledger, node_id, dispatch_id)


def finish_report_under_mutation(ledger: Ledger, node_id: str, dispatch_id: str) -> bool:
    state = ledger.read()
    attempt = state["nodes"][node_id]
    address = _attempt_address(ledger, node_id)
    submission = attempt.get("submission")
    if (
        attempt["status"] != "running"
        or address.dispatch_id != dispatch_id
        or submission is None
        or not _pilot_report_ready(state, address, require_ingress=False)
        or not any(
            event["event"] == "pilot_worker_stopped"
            and _same_stopped_attempt(event, address)
            and event.get("status") == "effects_stopped"
            for event in state["events"]
        )
    ):
        return False
    report = ledger.runs.read_input(ledger.root, "submission", submission["report_id"])
    ledger.finish(node_id, parse_report(report))
    return True


def prepare_managed_pilot_session(ledger: Ledger, node_id: str) -> None:
    """Retire a previously stopped physical session before claiming a new attempt."""
    from factory.isolated_runs.binding import mutation

    with mutation(ledger.root):
        state = ledger.read()
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        agent = agent_key(node)
        session = state["sessions"].get(agent)
        if state["nodes"][node_id]["status"] != "pending" or session is None:
            return
        evidence = next(
            (
                event
                for event in reversed(state["events"])
                if event["event"] == "pilot_worker_stopped"
                and event.get("status") == "effects_stopped"
                and event.get("handle") == session["handle"]
                and event.get("generation") == state.get("epochs", {}).get(agent, 0)
            ),
            None,
        )
        require(
            evidence is not None and bool(evidence.get("evidence")),
            "Previous physical worker cessation is unproved",
        )
        assert evidence is not None
        handoffs = {
            item["task"]: (
                f"Continue from the current packet and retained reports after attempt "
                f"{evidence['dispatch_id']} ceased."
            )
            for item in state["graph"]["nodes"]
            if item.get("agent") == agent
        }
        ledger.replace_session(
            agent,
            "Qualified worker was sealed for its previous attempt",
            evidence["evidence"],
            handoffs,
        )


def _failure_identity(report: Report, state: State) -> str:
    blocking_findings = []
    for finding in report.get("findings", []):
        if finding["status"] != "open":
            continue
        task_id = finding.get("task_id", report["task_id"])
        if "blocking" in finding:
            blocking = finding["blocking"]
        else:
            registered = state.get("review_findings", {}).get(task_id, {}).get(finding["id"])
            require(registered is not None, "Missing registered review finding identity")
            assert registered is not None
            blocking = registered["blocking"]
        if blocking:
            blocking_findings.append([task_id, finding["id"]])
    return graph_identity(
        [
            report["source_hash"],
            report["files"],
            report["stage_result"],
            [
                [
                    check["id"],
                    check["result"],
                    check.get("execution"),
                    check.get("exit_code"),
                    check.get("evidence") if not check.get("execution_id") else None,
                ]
                for check in sorted(report["checks"], key=lambda check: check["id"])
                if check["result"] in {"FAIL", "BLOCKED"}
            ],
            report.get("verification"),
            {
                key: [value["source"], value["status"], value["observation"]]
                for key, value in report.get("verifier_assessments", {}).items()
            },
            sorted(blocking_findings),
        ]
    )


def _linked_review_correction(
    ledger: Ledger, state: State, nodes: dict[str, Node]
) -> tuple[str, CorrectionRequest] | None:
    processes = current_database().processes
    for gate, binding in state.get("review_bindings", {}).items():
        reference = binding.get("report")
        if reference is None or state["nodes"][gate]["status"] != "pending":
            continue
        report = read_report(processes, ledger.root, reference)
        if report.get("next_action") != "repair_candidate":
            continue
        blocking = set(report.get("blocking_finding_ids", []))
        paths = required_repair_paths(report)
        if paths is None:
            continue
        ancestors_for_gate = [nodes[node_id] for node_id in ancestors(nodes, gate)]
        owners = [
            [node for node in ancestors_for_gate if path in node.get("owns", [])] for path in paths
        ]
        if (
            any(len(matched) != 1 for matched in owners)
            or len({matched[0]["id"] for matched in owners}) != 1
        ):
            continue
        owner = owners[0][0]
        agent = state["graph"]["agents"][agent_key(owner)]
        author = state["nodes"][owner["id"]]
        if (
            author["status"] != "done"
            or agent["role"] != "implementer"
            or owner["task"] in state.get("escalation_stops", {})
            or any(
                correction["node_id"] == owner["id"]
                and (old := correction.get("review_report_ref")) is not None
                and old["snapshot_id"] == reference["snapshot_id"]
                and set(read_report(processes, ledger.root, old).get("blocking_finding_ids", []))
                == blocking
                for correction in state.get("corrections", [])
            )
        ):
            continue
        return owner["id"], {
            "author_dispatch_id": author["dispatch_id"],
            "evidence_node": gate,
            "evidence_dispatch_id": reference["sha256"],
            "cause": "review",
            "kind": "quality",
            "reason": "Independent Review confirmed a defect in the current candidate",
            "terminal_evidence": reference["sha256"],
            "handoff": f"Resolve the blocking findings in Review publication {reference['sha256']}.",
        }
    return None


def _managed_stop_proof(ledger: Ledger, state: State, node_id: str) -> str | None:
    try:
        address = _attempt_address(ledger, node_id)
    except KeyError, OSError, Invalid:
        return None
    return next(
        (
            event["evidence"]
            for event in reversed(state["events"])
            if event["event"] == "pilot_worker_stopped"
            and event.get("status") == "effects_stopped"
            and event.get("evidence")
            and _same_stopped_attempt(event, address)
        ),
        None,
    )


def _advance_managed_diagnosis(ledger: Ledger, state: State, node: Node) -> bool:
    symptom = escalation.unresolved_symptom(state, node)
    if symptom is None or not _managed_stop_proof(ledger, state, node["id"]):
        return False
    task = state["graph"]["tasks"][node["task"]]
    original = state["nodes"][node["id"]]["report"]
    if original != report_history.read(ledger.root, symptom, history=ledger.history)[
        "report"
    ] or original["files"] != snapshot(ledger.root, task["scope"]):
        return False
    ledger.check_sources(state, task)
    diagnosis_id = "diagnose-" + symptom["dispatch_id"]
    diagnostic = next(
        (item for item in state["graph"]["nodes"] if item.get("diagnosis_for") == symptom),
        None,
    )
    if diagnostic is None:
        profile_id = state["config"]["_defaults"].get("bug-hunter")
        if profile_id is None:
            return False
        config = state["config"]
        profile = config["profiles"][profile_id]
        writer = config["profiles"][state["nodes"][node["id"]]["profile"]]
        model = config["models"][profile["model"]]
        writer_model = config["models"][writer["model"]]
        if (
            not profile["capabilities"]["read"]
            or profile["capabilities"]["edit"]
            or profile["runner"] != writer["runner"]
            or (
                profile["runner"] == "acpx"
                and (
                    profile.get("connection") != writer.get("connection")
                    or (model.get("id"), model.get("effort"))
                    != (writer_model.get("id"), writer_model.get("effort"))
                )
            )
            or (
                profile["runner"] == "native"
                and (
                    profile.get("harness") != writer.get("harness")
                    or profile.get("enforcement") != writer.get("enforcement")
                )
            )
        ):
            return False
        graph = deepcopy(state["graph"])
        if diagnosis_id in graph["agents"] or diagnosis_id in state["nodes"]:
            return False
        graph["agents"][diagnosis_id] = {"role": "bug-hunter", "profile": profile_id}
        graph["nodes"].append(
            {
                "id": diagnosis_id,
                "task": node["task"],
                "stage": "explore",
                "agent": diagnosis_id,
                "depends_on": [
                    dep["id"]
                    for dep in graph["nodes"]
                    if dep["stage"] == "accept" and dep["task"] in task.get("depends_on", [])
                ],
                "diagnosis_for": symptom,
                "owns": [],
                "resources": [],
            }
        )
        accept = next(
            dep
            for dep in graph["nodes"]
            if dep["stage"] == "accept" and dep["task"] == node["task"]
        )
        accept["depends_on"].append(diagnosis_id)
        with mutation(ledger.root):
            if ledger.read() != state:
                return False
            ledger._revise_managed_correction(
                graph, f"Investigate the symptom in {symptom['sha256']}"
            )
        return True
    if state["nodes"][diagnostic["id"]]["status"] != "done":
        return False
    proof = _managed_stop_proof(ledger, state, diagnostic["id"])
    if not proof:
        return False
    try:
        reference = escalation.symptom_repair(ledger, state, node, symptom, diagnostic)
        if reference is None:
            return False
        with mutation(ledger.root):
            ledger.correct(
                node["id"],
                {
                    "author_dispatch_id": symptom["dispatch_id"],
                    "evidence_node": node["id"],
                    "evidence_dispatch_id": symptom["dispatch_id"],
                    "diagnosis_dispatch_id": reference["dispatch_id"],
                    "cause": "tests",
                    "kind": "quality",
                    "reason": "BugHunter confirmed the reported symptom's cause",
                    "terminal_evidence": proof,
                    "handoff": (
                        f"Repair the defect in diagnosis {reference['path']}. "
                        f"Original symptom: {symptom['path']}."
                    ),
                },
            )
    except escalation.StaleDiagnosticEvidence:
        return False
    return True


def correct_managed_worktree_failure(ledger: Ledger, state: State) -> bool:
    """Route one diagnosed current defect to its unique assigned writer."""
    from factory.isolated_runs.binding import mutation

    if ledger.active_commands(state) or any(
        attempt["status"] in {"running", "reserved", "unknown"}
        for attempt in state["nodes"].values()
    ):
        return False
    nodes = {node["id"]: node for node in state["graph"]["nodes"]}
    if linked := _linked_review_correction(ledger, state, nodes):
        with mutation(ledger.root):
            ledger.correct(*linked)
        return True
    for node in nodes.values():
        attempt = state["nodes"][node["id"]]
        report = attempt.get("report")
        if (
            attempt["status"] != "blocked"
            or report is None
            or node["task"] in state.get("escalation_stops", {})
        ):
            continue
        if escalation.unresolved_symptom(state, node) is not None:
            if _advance_managed_diagnosis(ledger, state, node):
                return True
            continue
        cause: Literal["review", "static", "tests"]
        if (
            node["stage"] == "review"
            and report["outcome"] == "FAIL"
            and (
                report.get("verdict") == "NEEDS_WORK"
                or any(
                    item["status"] == "defect"
                    for item in report.get("verifier_assessments", {}).values()
                )
            )
        ):
            cause = "review"
        elif node["stage"] == "work" and report["stage_result"] in {"FAIL_CODE", "FAIL_TEST"}:
            cause = "tests"
        elif node["stage"] == "work" and report["stage_result"] == "BLOCKED_STATIC_FAILURE":
            cause = "static"
        else:
            continue
        targets = repair_targets(state, node)
        if node["stage"] == "work":
            targets = tuple(target for target in targets if target["node_id"] == node["id"])
            if not _managed_stop_proof(ledger, state, node["id"]):
                continue
        if len(targets) != 1:
            continue
        target = targets[0]
        author = nodes[target["node_id"]]
        if state["graph"]["agents"][agent_key(author)]["role"] != "implementer":
            continue
        previous = [
            correction["report_ref"]
            for correction in state.get("corrections", [])
            if correction["node_id"] == target["node_id"]
            and correction["cause"] == cause
            and "report_ref" in correction
        ]
        signature = _failure_identity(report, state)
        if any(
            _failure_identity(
                report_history.read(ledger.root, ref, history=ledger.history)["report"], state
            )
            == signature
            for ref in previous
        ):
            continue
        request: CorrectionRequest = {
            "author_dispatch_id": target["dispatch_id"],
            "evidence_node": node["id"],
            "evidence_dispatch_id": report["dispatch_id"],
            "cause": cause,
            "kind": "quality",
            "reason": report["summary"],
            "terminal_evidence": target["evidence"]["sha256"],
            "handoff": f"Address the current defect in retained report {target['evidence']['path']}.",
        }
        with mutation(ledger.root):
            ledger.correct(target["node_id"], request)
        return True
    return False


def _unanswered_escalation(state: State, text: str) -> bool:
    answers = state.get("isolated_answers", {})
    return not any(
        event["event"] == "isolated_question"
        and event.get("reason") == text
        and event.get("request_id") in answers
        for event in state["events"]
    )


def _quality_questions(state: State) -> Iterator[PilotQuestion]:
    seen = {
        question["waiting_generation"]
        for question in state.get("pilot_questions", {}).values()
        if "waiting_generation" in question
    }
    nodes = {node["id"]: node for node in state["graph"]["nodes"]}
    for task, stop in state.get("escalation_stops", {}).items():
        if stop["kind"] != "quality" or stop["decision"] != "human":
            continue
        node_id = stop["node_id"]
        attempt = state["nodes"][node_id]
        generation = stop_identity(state, task)
        if (
            generation in seen
            or attempt["status"] not in {"done", "blocked"}
            or "dispatch_id" not in attempt
        ):
            continue
        budget = RepairBudget(state, task)
        correction = next(
            (
                item
                for item in reversed(state.get("corrections", []))
                if item["task_id"] == task and item["decision"] in {"blocked", "human"}
            ),
            None,
        )
        evidence = stop.get("terminal_evidence")
        if correction is not None:
            reference = correction.get("report_ref") or correction.get("review_report_ref")
            if reference is not None:
                evidence = reference["sha256"]
            elif receipts := correction.get("check_receipts"):
                evidence = "check receipts " + ", ".join(receipts)
        if evidence is None:
            continue
        reason = (
            f"repair budget exhausted ({budget.used}/{budget.limit})"
            if stop["budget_exhausted"]
            else f"escalation requires an owner decision ({budget.used}/{budget.limit} repairs used)"
        )
        text = (
            f"Task {task} quality correction stopped: {reason}; "
            f"retained evidence {evidence}; "
            f"stop {generation}. Should the plan or scope be revised, "
            "or should the run be ended?"
        )
        agent = agent_key(nodes[node_id])
        yield PilotQuestion(
            id="question-" + uuid.uuid4().hex[:12],
            node_id=node_id,
            task_id=task,
            dispatch_id=attempt["dispatch_id"],
            agent_id=agent,
            epoch=state.get("epochs", {}).get(agent, 0),
            waiting_generation=generation,
            text=text,
            opened_at=time.time(),
            final_failure=False,
            delivery="open",
        )


def _open_quality_questions(ledger: Ledger, state: State) -> State:
    planned = tuple(_quality_questions(state))
    if not planned:
        return state
    with mutation(ledger.root), ledger.locked(wait=True):
        current = ledger.read()
        if current["status"] != "active" or current.get("pause_reason"):
            return current
        for question in planned if current == state else _quality_questions(current):
            current.setdefault("pilot_questions", {})[question["id"]] = question
            ledger.save(
                current,
                "pilot_question",
                node=question["node_id"],
                task=question["task_id"],
                dispatch_id=question["dispatch_id"],
                request_id=question["id"],
            )
        return current


def _managed_escalation(ledger: Ledger, state: State) -> str | None:
    if ledger.active_commands(state) or any(
        attempt["status"] in {"reserved", "running", "unknown"}
        for attempt in state["nodes"].values()
    ):
        return None
    for diagnostic in state["graph"]["nodes"]:
        if (
            (symptom := diagnostic.get("diagnosis_for")) is not None
            and state["nodes"][symptom["node_id"]].get("report_ref") == symptom
            and state["nodes"][symptom["node_id"]]["status"] == "blocked"
            and state["nodes"][diagnostic["id"]]["status"] == "done"
        ):
            try:
                ledger.check_diagnostic_evidence(state, diagnostic)
            except escalation.StaleDiagnosticEvidence as exc:
                if _unanswered_escalation(state, str(exc)):
                    return str(exc)
    for node in state["graph"]["nodes"]:
        attempt = state["nodes"][node["id"]]
        report = attempt.get("report")
        if attempt.get("engine_verification", {}).get("outcome") == "BLOCKED":
            reason = attempt.get("reason", "Verification evidence unavailable")
            text = f"Verification {node['id']} ({attempt['dispatch_id']}) is blocked: {reason}"
            if _unanswered_escalation(state, text):
                return text
        if (
            attempt["status"] == "blocked"
            and report is not None
            and report.get("stage_result")
            in {"UNKNOWN_CAUSE", "BLOCKED_UNTESTABLE", "BLOCKED_TOOL_ERROR"}
            and _managed_stop_proof(ledger, state, node["id"])
        ):
            try:
                retained = report_history.historical(
                    ledger.root, state, node["id"], attempt["dispatch_id"], history=ledger.history
                )
            except OSError, Invalid, KeyError:
                continue
            if retained["report"] != report:
                continue
            stage_result = str(report["stage_result"])
            reference = attempt.get("report_ref")
            if reference is None:
                continue
            guidance = (
                "Provide additional evidence about the unresolved symptom."
                if stage_result == "UNKNOWN_CAUSE"
                else "Restore the missing input or tool before retrying."
            )
            text = (
                f"Managed attempt {node['id']} ({attempt['dispatch_id']}) is blocked: "
                f"{stage_result}; cessation confirmed; retained report {reference['sha256']}. "
                f"{guidance}"
            )
            if _unanswered_escalation(state, text):
                return text
    return None


def _drive_managed_verification(
    ledger: Ledger,
    state: State,
    actions: dict[str, Any],
    visited: set[tuple[str, str]],
    waiting: set[tuple[str, str]],
    *,
    writer_waiting: bool,
) -> bool:
    candidates = (
        ()
        if any(
            attempt["status"] in {"reserved", "running", "unknown"}
            for attempt in state["nodes"].values()
        )
        else actions["verification_repairs"].values()
    )
    for repair in candidates:
        if _managed_stop_proof(ledger, state, repair["node_id"]):
            with mutation(ledger.root):
                ledger.correct(repair["node_id"], repair["request"])
            return True
    if writer_waiting:
        return False
    operation = next(
        (
            (key, ticket)
            for key, ticket in actions["verification_tickets"].items()
            if (key, ticket) not in visited
        ),
        None,
    )
    if operation is None:
        return False
    visited.add(operation)
    result = ledger.verify(*operation)
    if result.get("result") == "RUNNING" and any(
        record["dispatch_id"] == operation[1] and "owner" in record
        for record in ledger.active_commands(ledger.read()).values()
    ):
        waiting.add(operation)
    return True


def drive_managed_worktree_graph(
    ledger: Ledger,
    drive_attempt: Callable[[str], bool | None],
    *,
    stopped: Callable[[], bool],
    finalize: Callable[[], None],
    await_admission: Callable[[], None] | None = None,
    drive_review: Callable[[str], Literal["progress", "waiting", "held"]] | None = None,
    escalate: Callable[[str], None] | None = None,
) -> None:
    """Continue the locked Worktree graph from its durable attempts and gate state."""
    from factory.runtime.scheduling.claim_policy import private_writer

    visited: set[tuple[str, str]] = set()
    waiting: set[tuple[str, str]] = set()
    reconciled_checks: set[str] = set()
    reviewed: set[tuple[str, str]] = set()
    waiting_reviews: set[tuple[str, str]] = set()
    waiting_verifications: set[tuple[str, str]] = set()
    observed_events = 0
    while not stopped():
        state = ledger.read()
        if state["status"] != "active" or state.get("pause_reason"):
            return
        released = {
            event["node"]
            for event in state["events"][observed_events:]
            if event["event"] == "task_checkout_released"
        }
        observed_events = len(state["events"])
        visited.difference_update({item for item in visited if item[0] in released})
        state = _open_quality_questions(ledger, state)
        if state["status"] != "active" or state.get("pause_reason"):
            return
        pending_checks = set(ledger.active_commands(state)) - reconciled_checks
        if pending_checks:
            for execution_id in sorted(pending_checks):
                ledger.reconcile_check(execution_id)
            reconciled_checks.update(pending_checks)
            continue
        nodes = {
            node["id"]: node
            for node in state["graph"]["nodes"]
            if node["stage"] not in {"accept", "verify"}
        }
        current = next(
            (
                (node_id, state["nodes"][node_id]["dispatch_id"])
                for node_id in nodes
                if state["nodes"][node_id]["status"] != "pending"
                and (node_id, state["nodes"][node_id]["dispatch_id"]) not in visited
            ),
            None,
        )
        if current is not None:
            visited.add(current)
            if drive_attempt(current[0]):
                waiting.add(current)
            continue
        if correct_managed_worktree_failure(ledger, state):
            continue
        actions = ledger.next_actions()
        if _drive_managed_verification(
            ledger,
            state,
            actions,
            visited,
            waiting_verifications,
            writer_waiting=any(nodes[key].get("owns") for key, _ in waiting),
        ):
            continue
        if actions["acceptance"]:
            ledger.accept(actions["acceptance"][0])
            continue
        if actions["completion_eligible"]:
            finalize()
            return
        tickets = actions["assignment_tickets"]
        question_dispatches = {
            question["dispatch_id"]
            for question in state.get("pilot_questions", {}).values()
            if question["delivery"] in {"open", "saved", "unknown"}
            and question_is_current(state, question)
        }
        exclusive_wait = any(
            state["nodes"][key]["status"] in {"reserved", "running"}
            and ticket not in question_dispatches
            and not private_writer(state, nodes[key])
            for key, ticket in waiting
        )
        ready = (
            None
            if exclusive_wait
            else next(
                (key for key in nodes if key in tickets and (key, tickets[key]) not in visited),
                None,
            )
        )
        if ready is not None:
            ticket = (ready, tickets[ready])
            visited.add(ticket)
            if drive_attempt(ready):
                waiting.add(ticket)
            continue
        reviews = (
            (key, verifier.candidate_identity(ledger.root, state, nodes[key]))
            for key in actions.get("review_commands", {})
        )
        review = (
            None
            if any(private_writer(state, nodes[key]) for key, _ in waiting)
            else next((item for item in reviews if item not in reviewed), None)
        )
        if review is not None and state["final_review"]["launch"] == "auto":
            publication = ledger.sync_review(review[0])
            if drive_review is not None and publication["terminal"] is None:
                outcome = drive_review(publication["run_id"])
                if outcome == "progress":
                    continue
                if outcome == "waiting":
                    waiting_reviews.add(review)
            reviewed.add(review)
            continue
        waiting_for_owner = any(
            "waiting_generation" in question
            and question["delivery"] == "open"
            and question_is_current(state, question)
            for question in state.get("pilot_questions", {}).values()
        )
        if (
            waiting or waiting_reviews or waiting_verifications or waiting_for_owner
        ) and await_admission is not None:
            await_admission()
            visited.difference_update(waiting | waiting_verifications)
            waiting.clear()
            waiting_verifications.clear()
            reviewed.difference_update(waiting_reviews)
            waiting_reviews.clear()
            continue
        if escalate is not None and (reason := _managed_escalation(ledger, state)):
            escalate(reason)
        return


def _attempt_address(ledger: Ledger, node_id: str) -> AttemptAddress:
    return _state_address(ledger.read(), node_id)


def _state_address(state: State, node_id: str) -> AttemptAddress:
    attempt = state["nodes"][node_id]
    dispatch_id = attempt["dispatch_id"]
    event = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "transport_requested"
            and event.get("dispatch_id") == dispatch_id
            and event.get("operation") in {"create", "prompt"}
        ),
        None,
    )
    if event is None:
        require(
            not attempt.get("handle") and not attempt.get("prompt_submitted"),
            "Attempt lacks operation key",
        )
        key = graph_identity([state["run_id"], dispatch_id, "create"])
    else:
        require(bool(event.get("operation_key")), "Attempt lacks operation key")
        key = event["operation_key"]
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    generation = state.get("epochs", {}).get(agent_key(node), 0)
    return AttemptAddress(
        state["run_id"], node_id, dispatch_id, key, attempt.get("handle"), generation
    )


def _same_stopped_attempt(event: Mapping[str, object], address: AttemptAddress) -> bool:
    return (
        event.get("node") == address.node_id
        and event.get("dispatch_id") == address.dispatch_id
        and event.get("operation_key") == address.operation_key
        and event.get("handle") == address.handle
        and event.get("generation") == address.generation
    )


_REPORT_LIMIT = 1024 * 1024
_WORKER_REPORT_TIMEOUT = 30
# Leave time for the Native bridge to receive the response.
_NATIVE_REPORT_PREFLIGHT_SECONDS = _WORKER_REPORT_TIMEOUT - 5


@with_config(ConfigDict(strict=True, extra="forbid"))
class PilotCheckRequest(TypedDict):
    action: Literal["run-check"]
    node_id: Nonblank
    dispatch_id: Nonblank
    check_id: Nonblank
    request_id: Nonblank


PILOT_CHECK_REQUEST = TypeAdapter[PilotCheckRequest](PilotCheckRequest)


@with_config(ConfigDict(strict=True, extra="forbid"))
class WorkerQuestionTarget(TypedDict):
    node_id: Nonblank
    dispatch_id: Nonblank


class WorkerAsk(WorkerQuestionTarget):
    action: Literal["ask"]
    text: Nonblank
    final_failure: bool
    request_id: NotRequired[Nonblank]


class WorkerPollAnswer(WorkerQuestionTarget):
    action: Literal["poll-answer"]
    question_id: Nonblank


class WorkerAcknowledgeAnswer(WorkerQuestionTarget):
    action: Literal["ack-answer"]
    question_id: Nonblank
    command_id: Nonblank
    proof_file: Nonblank


class WorkerReadPacket(WorkerQuestionTarget):
    action: Literal["read-packet"]
    chunk: int
    received: str | None
    retained_ack: NotRequired[Nonblank]


class WorkerAcknowledgePacket(WorkerQuestionTarget):
    action: Literal["ack-packet"]
    received: Nonblank
    materials: Nonblank


type WorkerQuestionRequest = Annotated[
    WorkerAsk | WorkerPollAnswer | WorkerAcknowledgeAnswer, Field(discriminator="action")
]
WORKER_QUESTION_REQUEST = TypeAdapter[WorkerQuestionRequest](WorkerQuestionRequest)
type WorkerPacketRequest = Annotated[
    WorkerReadPacket | WorkerAcknowledgePacket, Field(discriminator="action")
]
WORKER_PACKET_REQUEST = TypeAdapter[WorkerPacketRequest](WorkerPacketRequest)


_WORKER_REJECTIONS = {
    "decision_reply": (
        "Invalid Decision submission. Follow submission_schema and resubmit on this assignment."
    ),
    "qa_resolution_evidence": (
        "Invalid QA resolution source evidence: use the exact changed path, side and line "
        "in source_evidence_locations, then resubmit on this ticket."
    ),
    "qa_reply": "Invalid QA reply: check the assigned QA contract and resubmit on this ticket.",
    "review_evidence": (
        "Invalid Review evidence: use only fields in evidence_schema; snapshot_id belongs "
        "to the direction result, not an evidence object. Correct and resubmit on this ticket."
    ),
    "review_test_context": (
        "Invalid Review test context: alongside reports, submit a top-level test_context "
        "object keyed by the operation numbers in test_context_submission. Each entry needs "
        "relation (explained or unclear) and a nonempty reason. Correct and resubmit on this ticket."
    ),
    "review_test_reading": (
        "Missing Review test reading receipts: this reply needs protected receipts for changed "
        "test fragments or the full old source of a deleted test. Report the missing receipt "
        "if it cannot be obtained in the current assignment."
    ),
    "review_reply": (
        "Invalid Review reply: check direction identities, gates and evidence against the "
        "packet and resubmit on this ticket."
    ),
    "invalid_assessment": (
        "Invalid workflow report draft: check the assigned assessment keys, sources, "
        "evidence and outcome."
    ),
    "review_criteria": (
        "Invalid workflow report draft: answer each selected project review criterion in review_checks."
    ),
    "review_unavailable": (
        "Worker request rejected: the pinned Review or Git evidence is unavailable or stale."
    ),
    "evidence_unavailable": (
        "Worker request rejected: ask the coordinator to check the protected checkout."
    ),
}


def _worker_exchange(path: Path, request: object, *, timeout: int | None) -> object:
    payload = json.dumps(request).encode("utf-8") + b"\n"
    require(len(payload) <= _REPORT_LIMIT, "Worker request is too large")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(payload)
        with connection.makefile("rb") as stream:
            response = stream.readline(_REPORT_LIMIT + 1)
    require(len(response) <= _REPORT_LIMIT and response.endswith(b"\n"), "Invalid worker response")
    result = json.loads(response)
    require(isinstance(result, dict), "Worker request rejected")
    if result.get("ok") is not True:
        code = result.get("code")
        message = _WORKER_REJECTIONS.get(code) if isinstance(code, str) else None
        raise ValueError(message or "Worker request rejected")
    return result["result"]


def submit_worker_draft(path: Path, draft: object, receipt_ids: list[str]) -> object:
    """Submit one typed draft over the protected pilot channel."""
    return _worker_exchange(
        path, {"draft": draft, "receipt_ids": receipt_ids}, timeout=_WORKER_REPORT_TIMEOUT
    )


def execute_worker_check(
    path: Path, node_id: str, dispatch_id: str, check_id: str, request_id: str
) -> object:
    """Wait for the existing command controller's receipt."""
    request: PilotCheckRequest = {
        "action": "run-check",
        "node_id": node_id,
        "dispatch_id": dispatch_id,
        "check_id": check_id,
        "request_id": request_id,
    }
    return _worker_exchange(path, request, timeout=None)


def ask_worker_question(
    path: Path, node_id: str, dispatch_id: str, text: str, *, final_failure: bool = False
) -> object:
    request: WorkerAsk = {
        "action": "ask",
        "node_id": node_id,
        "dispatch_id": dispatch_id,
        "text": text,
        "final_failure": final_failure,
    }
    opened = _worker_exchange(path, request, timeout=30)
    require(isinstance(opened, str), "Worker question response has no identity")
    assert isinstance(opened, str)
    poll: WorkerPollAnswer = {
        "action": "poll-answer",
        "node_id": node_id,
        "dispatch_id": dispatch_id,
        "question_id": opened,
    }
    while True:
        if (reply := _worker_exchange(path, poll, timeout=30)) is not None:
            return reply
        time.sleep(0.25)


def acknowledge_worker_answer(
    path: Path, node_id: str, dispatch_id: str, question_id: str, command_id: str, proof_file: str
) -> object:
    request: WorkerAcknowledgeAnswer = {
        "action": "ack-answer",
        "node_id": node_id,
        "dispatch_id": dispatch_id,
        "question_id": question_id,
        "command_id": command_id,
        "proof_file": proof_file,
    }
    return _worker_exchange(path, request, timeout=30)


def _worker_question(
    ledger: Ledger, address: AttemptAddress, request: WorkerQuestionRequest
) -> object:
    from factory.isolated_runs.binding import mutation

    require(
        (request["node_id"], request["dispatch_id"]) == (address.node_id, address.dispatch_id),
        "Question belongs to another worker attempt",
    )
    with mutation(ledger.root) as run_id:
        require(
            run_id == address.run_id,
            "Question no longer belongs to the current worker session",
        )
        if request["action"] == "ask":
            state = ledger.read()
            require(
                _state_address(state, address.node_id) == address,
                "Question no longer belongs to the current worker session",
            )
            attempt = state["nodes"][address.node_id]
            require(
                "packet_receipt" not in attempt or packet_confirmed(attempt),
                "Acknowledge the packet before asking an owner question",
            )
            return open_pilot_question(
                ledger,
                address.node_id,
                address.dispatch_id,
                request["text"],
                final_failure=request["final_failure"],
                worker_request_id=request.get("request_id"),
            )["id"]
        question_id = request["question_id"]
        if request["action"] == "ack-answer":
            _require_worker_question(ledger.read(), address, question_id)
            recorded = acknowledge_pilot_answer(
                ledger,
                address.node_id,
                question_id,
                request["command_id"],
                address.dispatch_id,
                request["proof_file"],
            )
            return {"question": recorded["id"], "delivery": recorded["delivery"]}
        delivery = issue_pilot_answer(ledger, question_id, address=address)
        if delivery is None:
            return None
        answer, proof_file = delivery
        return {
            "question": answer["id"],
            "command": answer["command_id"],
            "dispatch": answer["dispatch_id"],
            "epoch": answer["epoch"],
            "answer": answer["answer"],
            "authorize_failure": answer["authorize_failure"],
            "proof_file": proof_file,
        }


def _worker_packet(
    ledger: Ledger,
    address: AttemptAddress,
    request: WorkerPacketRequest,
    packet_offer: Callable[[str | None], None] | None,
) -> object:
    require(
        (request["node_id"], request["dispatch_id"]) == (address.node_id, address.dispatch_id)
        and address.handle is not None,
        "Packet belongs to another worker attempt",
    )

    def offered(state: State) -> Dispatch:
        require(
            _state_address(state, address.node_id) == address,
            "Packet no longer belongs to the current worker session",
        )
        attempt = state["nodes"][address.node_id]
        require(
            attempt.get("prompt_submitted") is True
            and attempt.get("packet_receipt") == address.dispatch_id,
            "Packet was not offered by this worker transport",
        )
        return attempt

    with mutation(ledger.root) as run_id:
        require(
            run_id == address.run_id or (run_id is None and packet_offer is not None),
            "Packet no longer belongs to the current worker session",
        )
        # A continuing session freezes its offer under a separate journal lock.
        # Revalidate its address after that mutation before releasing any bytes.
        if (
            packet_offer is not None
            and request["action"] == "read-packet"
            and request["chunk"] == 1
        ):
            attempt = offered(ledger.read())
            if "packet_file" not in attempt:
                require(
                    request["received"] is None and "acpx_session_sha256" in attempt,
                    "A persistent packet must begin at its first chunk",
                )
                packet_offer(request.get("retained_ack"))
        with ledger.locked(wait=True):
            state = ledger.read()
            attempt = offered(state)
            meta = attempt.get("packet_file")
            require(meta is not None, "Packet has no frozen offer")
            runner = state["config"]["profiles"][attempt["profile"]]["runner"]
            if request["action"] == "read-packet":
                return packets.read_packet_locked(
                    ledger,
                    state,
                    address.node_id,
                    meta,
                    request["chunk"],
                    request["received"],
                    recipient=address.handle,
                    runner=runner,
                )
            packets.confirm_packet_locked(
                ledger,
                state,
                address.node_id,
                meta,
                request["received"],
                request["materials"],
                recipient=address.handle,
                runner=runner,
            )
            return {"dispatch": address.dispatch_id, "status": "acknowledged"}


def submit_worker_review(path: Path, submission: dict[str, object]) -> object:
    return _worker_exchange(path, {"action": "review-submit", **submission}, timeout=30)


def _report_rejection(error: ValueError) -> str | None:
    """Return only fixed public categories, never validator or host details."""
    message = str(error)
    if message.startswith(
        (
            "Missing required review criteria",
            "Unknown/duplicate review criterion",
            "Invalid review_checks",
        )
    ):
        return "review_criteria"
    if message.startswith(
        ("Verifier ", "Judge ", "CHECKS_REQUESTED ", "Only a Definition of Done")
    ):
        return "invalid_assessment"
    if message.startswith(
        ("Code Review ", "Synchronize the final Code Review", "review ", "Pinned source evidence")
    ):
        return "review_unavailable"
    return None


class _WritePreflightTimeout(Invalid):
    pass


def _require_write_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _WritePreflightTimeout("Write evidence preflight timed out")


def _draft_evidence_digest(directory: int, name: str, deadline: float) -> str:
    path = Path(name)
    require(
        bool(path.parts)
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == name
        and "\\" not in name,
        "Invalid evidence path",
    )
    _require_write_time(deadline)
    directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as opened:
        try:
            for part in path.parts[:-1]:
                directory = os.open(part, directory_flags, dir_fd=directory)
                opened.callback(os.close, directory)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return "DELETED"
        opened.callback(os.close, fd)
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Evidence must be a regular file"
        )
        checksum = sha256()
        remaining = info.st_size
        while remaining:
            _require_write_time(deadline)
            chunk = os.read(fd, min(remaining, 256 * 1024))
            require(chunk, "Evidence changed while reading")
            checksum.update(chunk)
            remaining -= len(chunk)
        current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        _require_write_time(deadline)
        require(
            os.path.samestat(info, current)
            and current.st_nlink == 1
            and (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            == (current.st_size, current.st_mtime_ns, current.st_ctime_ns),
            "Write evidence changed while reading",
        )
        return checksum.hexdigest()


def _draft_evidence_snapshot(root: Path, paths: list[str], *, deadline: float) -> dict[str, str]:
    if not paths:
        return {}
    directory = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        return {name: _draft_evidence_digest(directory, name, deadline) for name in paths}
    finally:
        os.close(directory)


def _pending_report_version(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _reject_finding_extra(error_type: str, field: tuple[str | int, ...]) -> None:
    from factory.runtime.reports.review_findings import FindingHandoffError

    if (
        error_type == "extra_forbidden"
        and len(field) == 3
        and field[0] == "findings"
        and isinstance(field[1], int)
        and 0 <= field[1] <= 9999
        and isinstance(field[2], str)
    ):
        name = field[2] if field[2] in {"severity", "file", "line", "fix"} else "unknown"
        raise FindingHandoffError(
            "Unsupported finding field", "finding_extra", missing=[str(field[1]), name]
        ) from None


def _check_error_field(error_type: str, field: tuple[str | int, ...]) -> str | None:
    if (
        len(field) < 2
        or field[0] not in {"checks", "review_checks"}
        or not isinstance(field[1], int)
        or not 0 <= field[1] <= 9999
    ):
        return None
    if field[0] == "checks" and field[-1] == "evidence" and error_type == "string_type":
        return f"checks:{field[1]}:evidence"
    if field[0] == "review_checks":
        if field[-1] == "evidence" and error_type in {"string_type", "string_pattern_mismatch"}:
            return f"review_checks:{field[1]}:evidence"
        if len(field) == 2 and error_type == "union_tag_invalid":
            return f"review_checks:{field[1]}:result"
    return None


def _reject_draft_validation(exc: ValidationError) -> NoReturn:
    from factory.runtime.reports.review_findings import FindingHandoffError

    code = "invalid_assessment"
    check_fields: set[str] = set()
    for error in exc.errors(include_url=False, include_input=False):
        field = error["loc"]
        _reject_finding_extra(error["type"], field)
        if field[:1] == ("write_result",):
            code = "write_schema"
            break
        if field[:1] == ("finding_updates",):
            code = {
                "evidence": "finding_evidence",
                "id": "finding_id",
                "status": "finding_owner",
                "task_id": "finding_owner",
            }.get(str(field[-1]), "finding_owner")
            break
        check_field = _check_error_field(error["type"], field)
        if check_field is not None and len(check_fields) < 20:
            check_fields.add(check_field)
    if code == "invalid_assessment" and check_fields:
        raise FindingHandoffError(
            "Invalid workflow report draft", "check_fields", missing=sorted(check_fields)
        ) from None
    raise FindingHandoffError("Invalid workflow report draft", code) from None


def _parse_macos_draft(draft: dict[str, object]) -> ReportDraft | ValidationError:
    from factory.runtime.state_io import DRAFT

    try:
        return DRAFT.validate_python(draft)
    except ValidationError as exc:
        if not verifier.has_forbidden_verdict(draft):
            _reject_draft_validation(exc)
        return exc


def _admit_macos_draft(
    role: str, draft: dict[str, object], parsed: ReportDraft | ValidationError
) -> ReportDraft:
    from factory.runtime.reports.review_findings import FindingHandoffError

    if role == "verifier" and verifier.has_forbidden_verdict(draft):
        raise FindingHandoffError("Verifier must omit verdict", "verifier_verdict")
    if isinstance(parsed, ValidationError):
        _reject_draft_validation(parsed)
    return parsed


def _install_macos_report(
    ledger: Ledger,
    address: AttemptAddress,
    path: Path,
    draft: dict[str, object],
    receipt_ids: list[str],
    draft_root: Path | None = None,
    *,
    deadline: float | None = None,
) -> None:
    from factory.isolated_runs.binding import mutation
    from factory.runtime.reports import finish_requirements, write_handoff
    from factory.runtime.reports.review_findings import (
        FindingHandoffError,
        missing_blocking_findings,
        validate_author_handoff,
        validate_reviewer_identity,
    )
    from factory.runtime.workflow_core import atomic_json

    preflight_deadline = (
        time.monotonic() + _NATIVE_REPORT_PREFLIGHT_SECONDS if deadline is None else deadline
    )
    _require_write_time(preflight_deadline)
    parse_result = _parse_macos_draft(draft)

    @contextmanager
    def admit() -> Iterator[tuple[State, Node]]:
        with mutation(ledger.root) as run_id, ledger.locked(wait=True):
            _require_write_time(preflight_deadline)
            state = ledger.read()
            current = state["nodes"][address.node_id]
            require(
                run_id == address.run_id
                and state["status"] == "active"
                and current["status"] == "running"
                and current.get("prompt_submitted") is True
                and _state_address(state, address.node_id) == address,
                "Draft no longer belongs to the current worker session",
            )
            require(
                "packet_receipt" not in current or packet_confirmed(current),
                "Acknowledge the packet before submitting a report",
            )
            revoked = path.with_name("revoked.json")
            require(
                not path.is_symlink() and not revoked.exists() and not revoked.is_symlink(),
                "Invalid macOS pending report path",
            )
            node = next(n for n in state["graph"]["nodes"] if n["id"] == address.node_id)
            yield state, node

    def store_pending() -> None:
        record = {"draft": draft, "receipt_ids": receipt_ids, "address": asdict(address)}
        _require_write_time(preflight_deadline)
        atomic_json(path, record)

    with admit() as (state, node):
        role = state["graph"]["agents"][agent_key(node)]["role"]
        parsed = _admit_macos_draft(role, draft, parse_result)
        current = state["nodes"][address.node_id]
        task = state["graph"]["tasks"][node["task"]]
        require(
            parsed["source_hash"] == state["graph"]["sources"][task["source"]]["hash"]
            and parsed.get("task_id", node["task"]) == node["task"]
            and parsed.get("slice_id", task["slice"]) == task["slice"],
            "Stale report identity",
        )
        validate_author_handoff(state, node, parsed)
        validate_reviewer_identity(state, node, parsed)
        if role == "verifier":
            requirements = verifier.verifier_requirements(state, node)
            missing = sorted(
                requirements.keys() - (parsed.get("verifier_assessments") or {}).keys()
            )
            if missing:
                raise FindingHandoffError(
                    "Missing Verifier assessments", "verifier_missing", missing=missing
                )
            if parsed["outcome"] == "PASS":
                missing = missing_blocking_findings(state, node, parsed)
                if missing:
                    raise FindingHandoffError(
                        "Missing blocking Implement findings",
                        "verifier_findings_missing",
                        missing=missing[:20],
                    )
        if parsed["outcome"] == "PASS" and role in {"judge", "verifier"}:
            obligations = finish_requirements.requirements(
                state["config"]["_project"]["data"], node, task, role
            )
            checks = parsed.get("checks", [])
            unassigned = finish_requirements.first_unassigned_check(obligations, checks)
            if unassigned is not None:
                rejected = next(
                    (
                        spec["id"]
                        for spec in task["required_checks"]
                        if spec["id"] == unassigned["id"]
                    ),
                    None,
                )
                raise FindingHandoffError(
                    "Check not assigned to this node", "check_scope", check_id=rejected
                ) from None
            for spec in obligations["required_checks"]:
                if spec["kind"] != "observation":
                    continue
                matching = [check for check in checks if check["id"] == spec["id"]]
                differences = finish_requirements.observation_feedback(spec, matching)
                if differences:
                    raise FindingHandoffError(
                        "Invalid required observation",
                        "observation_invalid",
                        check_id=spec["id"],
                        missing=differences,
                    ) from None
        if (
            parsed["outcome"] == "PASS"
            and current.get("role") == "implementer"
            and node.get("owns")
        ):
            pending_version = _pending_report_version(path)
        else:
            _validate_receipt_scope(role, receipt_ids)
            store_pending()
            return

    # The live writer controls evidence I/O. Release both locks before reading it.
    root = ledger.root if draft_root is None else draft_root
    read_snapshot = partial(_draft_evidence_snapshot, deadline=preflight_deadline)
    try:
        offer = parsed.get("write_result")
        proof = (
            write_handoff.capture(root, state, node, offer, read_snapshot=read_snapshot)
            if offer
            else None
        )
        gaps = write_handoff.assess(
            root, state, node, current, proof, read_snapshot=read_snapshot
        ).gaps
    except _WritePreflightTimeout:
        raise
    except OSError, ValueError:
        _require_write_time(preflight_deadline)
        raise FindingHandoffError("Invalid write evidence", "write_invalid") from None
    _require_write_time(preflight_deadline)
    if gaps:
        raise FindingHandoffError(
            "Incomplete write handoff: " + ", ".join(gaps.values()),
            "write_missing",
            missing=list(gaps),
        )
    with admit() as (latest, latest_node):
        require(
            latest["revision"] == state["revision"]
            and latest_node == node
            and latest["nodes"][address.node_id].get("write_deliveries")
            == current.get("write_deliveries")
            and _pending_report_version(path) == pending_version,
            "Write handoff changed during preflight",
        )
        validate_author_handoff(latest, latest_node, parsed)
        store_pending()


def _validate_receipt_scope(role: str, receipt_ids: list[str]) -> None:
    from factory.runtime.reports.review_findings import FindingHandoffError

    # A Verifier cites engine evidence by reference and owns no command executions.
    if receipt_ids and role == "verifier":
        raise FindingHandoffError("Unexpected Verifier receipts", "receipt_scope")


def _receive_macos_report(
    ledger: Ledger,
    address: AttemptAddress,
    path: Path,
    draft: dict[str, object],
    receipt_ids: list[str],
    draft_root: Path | None,
    *,
    deadline: float,
) -> dict[str, object]:
    from factory.runtime.reports.review_findings import FindingHandoffError

    try:
        _install_macos_report(
            ledger, address, path, draft, receipt_ids, draft_root, deadline=deadline
        )
    except _WritePreflightTimeout:
        return {"ok": False, "code": "write_timeout"}
    except FindingHandoffError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "finding_id": exc.finding_id,
            "missing": exc.missing,
            "check_id": exc.check_id,
        }
    return {
        "ok": True,
        "result": {
            "report_id": graph_identity(["pending-report", draft, sorted(receipt_ids)]),
            "dispatch_id": address.dispatch_id,
        },
    }


class _WorkerReportServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, address: str, handler: type[socketserver.StreamRequestHandler]) -> None:
        self.context = copy_context()
        super().__init__(address, handler)

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: str
    ) -> None:
        self.context.copy().run(super().process_request_thread, request, client_address)


@contextmanager
def worker_report_ingress(
    ledger: Ledger,
    address: AttemptAddress,
    path: Path,
    *,
    worker_uid: int,
    worker_gid: int,
    review_delivery: Callable[[dict[str, Any]], object] | None = None,
    macos_pending_path: Path | None = None,
    macos_draft_root: Path | None = None,
    local: bool = False,
    packet_offer: Callable[[str | None], None] | None = None,
) -> Iterator[None]:
    """Serve typed drafts for one exclusive pilot worker identity.

    The caller owns the socket directory and must enforce exclusive use of the
    worker UID on Linux, or the private native Local socket directory. Ledger
    remains writable only by Runtime.
    """
    require(worker_uid > 0 and worker_gid > 0, "Invalid report ingress identity")
    parent = path.parent
    parent_info = parent.stat()
    if local:
        require(
            sys.platform in {"darwin", "linux"}
            and not parent.is_symlink()
            and parent_info.st_uid == os.geteuid()
            and not parent_info.st_mode & 0o022
            and bool(parent_info.st_mode & 0o100),
            "Local report ingress directory is not protected",
        )
    else:
        require(
            not parent.is_symlink()
            and parent_info.st_uid == os.geteuid()
            and parent_info.st_gid == worker_gid
            and not parent_info.st_mode & 0o027
            and bool(parent_info.st_mode & 0o010),
            "Report ingress directory is not protected",
        )
    require(not path.is_symlink(), "Report ingress socket is a symlink")
    environment = settings()
    if path.exists():
        info = path.lstat()
        require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid(), "Foreign socket")
        with socket.socket(socket.AF_UNIX) as probe:
            outcome = probe.connect_ex(str(path))
        require(outcome in {errno.ECONNREFUSED, errno.ENOENT}, "Report ingress is already active")
        path.unlink()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(_WORKER_REPORT_TIMEOUT)
            if _worker_peer_uid(self.request, local=local) != worker_uid:
                return
            try:
                payload = self.rfile.readline(_REPORT_LIMIT + 1)
                received_at = time.monotonic()
                require(len(payload) <= _REPORT_LIMIT and payload.endswith(b"\n"), "Invalid draft")
                request: Any = json.loads(payload)
                if review_delivery is not None:
                    require(
                        isinstance(request, dict) and request.get("action") == "review-submit",
                        "Review ingress only accepts the assigned semantic reply",
                    )
                    try:
                        with use_environment(environment):
                            result = review_delivery(request)
                    except ValueError as exc:
                        code = {
                            "Invalid managed Decision reply: follow submission_schema and "
                            "submission_instructions, then resubmit on the same dispatch": "decision_reply",
                            "Invalid managed Review evidence": "review_evidence",
                            "Invalid managed Review test context": "review_test_context",
                            "Missing managed Review test reading receipts": "review_test_reading",
                            "Invalid managed Review reply": "review_reply",
                            "Invalid managed QA resolution evidence": "qa_resolution_evidence",
                            "Invalid managed QA reply": "qa_reply",
                        }.get(str(exc))
                        if code is None:
                            raise
                        self.wfile.write(json.dumps({"ok": False, "code": code}).encode() + b"\n")
                        return
                    self.wfile.write(json.dumps({"ok": True, "result": result}).encode() + b"\n")
                    return
                if isinstance(request, dict) and request.get("action") == "run-check":
                    check = PILOT_CHECK_REQUEST.validate_python(request)
                    require(
                        check["node_id"] == address.node_id
                        and check["dispatch_id"] == address.dispatch_id
                        and address.handle is not None,
                        "Check belongs to another attempt",
                    )
                    assert address.handle is not None
                    with use_environment(environment):
                        result = run_check(
                            ledger,
                            address.node_id,
                            check["check_id"],
                            check["request_id"],
                            expected_dispatch=address.dispatch_id,
                            pilot_prompt={
                                "operation_key": address.operation_key,
                                "handle": address.handle,
                                "generation": address.generation,
                            },
                        )
                    self.wfile.write(json.dumps({"ok": True, "result": result}).encode() + b"\n")
                    return
                if isinstance(request, dict) and request.get("action") in {
                    "read-packet",
                    "ack-packet",
                }:
                    with use_environment(environment):
                        result = _worker_packet(
                            ledger,
                            address,
                            WORKER_PACKET_REQUEST.validate_python(request),
                            packet_offer,
                        )
                    self.wfile.write(json.dumps({"ok": True, "result": result}).encode() + b"\n")
                    return
                if isinstance(request, dict) and request.get("action") in (
                    "ask",
                    "poll-answer",
                    "ack-answer",
                ):
                    require(packet_offer is None, "Owner questions require managed Control")
                    with use_environment(environment):
                        result = _worker_question(
                            ledger, address, WORKER_QUESTION_REQUEST.validate_python(request)
                        )
                    self.wfile.write(json.dumps({"ok": True, "result": result}).encode() + b"\n")
                    return
                require(
                    isinstance(request, dict)
                    and set(request) == {"draft", "receipt_ids"}
                    and isinstance(request["draft"], dict)
                    and isinstance(request["receipt_ids"], list)
                    and all(isinstance(item, str) for item in request["receipt_ids"]),
                    "Invalid draft",
                )
                draft = request["draft"]
                require(
                    draft.get("run_id") == address.run_id
                    and draft.get("node_id") == address.node_id
                    and draft.get("dispatch_id") == address.dispatch_id,
                    "Draft belongs to another attempt",
                )
                if macos_pending_path is not None:
                    with use_environment(environment):
                        response = _receive_macos_report(
                            ledger,
                            address,
                            macos_pending_path,
                            draft,
                            request["receipt_ids"],
                            macos_draft_root,
                            deadline=received_at + _NATIVE_REPORT_PREFLIGHT_SECONDS,
                        )
                else:
                    try:
                        with use_environment(environment):
                            report = ledger.prepare_report(
                                address.node_id,
                                draft,
                                request["receipt_ids"],
                                submit=True,
                                expected_generation=address.generation,
                                expected_handle=address.handle,
                                expected_operation_key=address.operation_key,
                            )
                    except subprocess.SubprocessError:
                        self.wfile.write(b'{"ok":false,"code":"review_unavailable"}\n')
                        return
                    except OSError:
                        self.wfile.write(b'{"ok":false,"code":"evidence_unavailable"}\n')
                        return
                    except ValueError as exc:
                        code = _report_rejection(exc)
                        self.wfile.write(json.dumps({"ok": False, "code": code}).encode() + b"\n")
                        return
                    response = {
                        "ok": True,
                        "result": {
                            "report_id": graph_identity(["submission", report]),
                            "dispatch_id": report["dispatch_id"],
                        },
                    }
            except BrokenPipeError, ConnectionResetError:
                # The durable request stands. A dropped response is an uncertain delivery.
                return
            except ContextNotRetained:
                response = {"ok": False, "code": "acpx_continuity_unavailable"}
            except OSError, ValueError, KeyError, TypeError:
                response = {"ok": False, "error": "Report submission rejected"}
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(json.dumps(response).encode("utf-8") + b"\n")

    server = _WorkerReportServer(str(path), Handler)
    try:
        if local:
            os.chmod(path, 0o600)
        else:
            os.chown(path, -1, worker_gid)
            os.chmod(path, 0o660)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
    finally:
        server.server_close()
        path.unlink(missing_ok=True)


def reconcile_pilot_attempt(
    ledger: Ledger,
    node_id: str,
    *,
    observer: CessationObserver | None = None,
    seal_report: bool = False,
    release: Callable[[State, AttemptAddress], bool] | None = None,
) -> bool:
    return _reconcile_pilot_attempt(
        ledger,
        node_id,
        default_cessation_observer(stop=False) if observer is None else observer,
        seal_report=seal_report,
        release=release,
    )


def reconcile_pilot_unstarted(ledger: Ledger, node_id: str, dispatch_id: str) -> bool:
    """Verify the host journal's pre-creation boundary for this exact attempt."""
    require(_attempt_address(ledger, node_id).dispatch_id == dispatch_id, "Wrong dispatch")
    return _reconcile_pilot_attempt(ledger, node_id, JournalUnstartedObserver(ledger))


def _reconcile_pilot_attempt(
    ledger: Ledger,
    node_id: str,
    observer: CessationObserver,
    *,
    seal_report: bool = False,
    release: Callable[[State, AttemptAddress], bool] | None = None,
) -> bool:
    """Record an injected trusted adapter's attempt-bound positive observation once."""
    from factory.isolated_runs.binding import control_directory, read_binding, runtime_fingerprint

    control = control_directory()
    require(control is not None, "Pilot observation requires a bound Runtime")
    assert control is not None
    binding = read_binding(control)
    with ledger.locked():
        address = _attempt_address(ledger, node_id)
        state = ledger.read()
        require(
            Path(binding.workspace) == ledger.root
            and binding.run_id == address.run_id
            and binding.runtime_sha256 is not None
            and (
                binding.worker_scope is not None
                or binding.task == "factory-pilot:sha256:" + binding.runtime_sha256
            ),
            "Pilot observation binding differs from the current attempt",
        )
        require(
            runtime_fingerprint(state) == binding.runtime_sha256,
            "Pilot observation binding differs from the current attempt",
        )
        if any(
            event["event"] == "pilot_worker_stopped" and _same_stopped_attempt(event, address)
            for event in state["events"]
        ):
            return True
        if (
            seal_report
            and state["nodes"][node_id]["status"] == "unknown"
            and not (control / "stop.json").is_file()
            and _pilot_report_ready(state, address, require_ingress=True)
        ):
            observer = default_cessation_observer(stop=True)
    observation = observer.observe(address)
    if observation is None or observation.kind == "cancel_ack":
        return False
    require(observation.address == address, "Cessation evidence belongs to another attempt")
    require(observation.kind in {"not_created", "effects_stopped"}, "Unproved worker outcome")
    require(bool(observation.proof_id.strip()), "Missing verified observation identity")
    with lock(control / "receiver.lock", wait=True), ledger.locked():
        require(read_binding(control) == binding, "Pilot observation binding changed")
        require(_attempt_address(ledger, node_id) == address, "Attempt changed during observation")
        state = ledger.read()
        attempt = state["nodes"][node_id]
        if any(
            event["event"] == "pilot_worker_stopped" and _same_stopped_attempt(event, address)
            for event in state["events"]
        ):
            return True
        if isinstance(observer, JournalUnstartedObserver):
            require(observer.observe(address) == observation, "Unstarted observation changed")
        require(attempt["status"] in {"unknown", "done", "blocked"}, "Attempt is still active")
        if observation.kind == "not_created":
            require(
                not attempt.get("handle") and not attempt.get("prompt_submitted"),
                "Worker was bound or sent",
            )
        else:
            require(bool(address.handle), "Stopped worker has no bound session")
        if release is not None and not release(state, address):
            return False
        record_pilot_cessation(
            ledger, state, observation, stopped=(control / "stop.json").is_file()
        )
    return True


def record_pilot_cessation(
    ledger: Ledger,
    state: State,
    observation: CessationObservation,
    *,
    stopped: bool,
) -> None:
    """Apply verified cessation under the receiver and journal locks."""
    address = observation.address
    attempt = state["nodes"][address.node_id]
    if attempt["status"] == "unknown":
        status = (
            "running"
            if observation.kind == "effects_stopped"
            and not stopped
            and _pilot_report_ready(state, address, require_ingress=False)
            else "blocked"
        )
        dispatch.reconcile(attempt, status, observation.proof_id)
    details: dict[str, object] = {
        "node": address.node_id,
        "dispatch_id": address.dispatch_id,
        "operation_key": address.operation_key,
        "generation": address.generation,
        "status": observation.kind,
        "evidence": observation.proof_id,
    }
    if address.handle is not None:
        details["handle"] = address.handle
    if observation.usage is not None:
        details["managed_acpx_usage"] = observation.usage
    if observation.direct_requests and not any(
        event.get("dispatch_id") == address.dispatch_id and event["event"] == "transport_returned"
        for event in state["events"]
    ):
        details["pydantic_requests"] = observation.direct_requests
    ledger.save(state, "pilot_worker_stopped", **details)
