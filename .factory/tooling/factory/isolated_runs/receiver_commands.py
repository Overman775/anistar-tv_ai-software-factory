"""Runner-side receiver commands."""

import json
import os
import stat
import time
import uuid
from pathlib import Path
from typing import Literal

from factory.contracts.admission import (
    WorkerConfirmation,
    WorkerScope,
    WorkerTicket,
)
from factory.contracts.runs import AnswerCommand
from factory.environment import settings, use_environment
from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs import receiver_read, receiver_records
from factory.isolated_runs.binding import (
    CONTROL,
    Binding,
    Lease,
    control_directory,
    read_binding,
    worker_ticket,
)
from factory.isolated_runs.contracts import (
    TIMEOUT_REASON,
    Answer,
    ExpiryReceipt,
    Question,
    QuestionExpiry,
    Run,
)
from factory.runtime import command_worker
from factory.runtime.contracts import (
    agent_key,
)
from factory.runtime.implement_runtime import (
    pilot_question_is_open,
    record_pilot_answer_locked,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    lock,
    relative,
    require,
)


def managed_answer(
    directory: Path,
    scope: WorkerScope,
    command: AnswerCommand,
    *,
    installed: tuple[Run, Binding] | None = None,
) -> receiver_records.AnswerDelivery:
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        require(
            binding.worker_scope == scope
            and binding_rules.programmatic(binding)
            and (binding.local_generation is not None) == (installed is not None)
            and (installed is None or installed[1] == binding),
            "Wrong answer binding",
        )
        receiver_read.require_sandbox_start(directory, binding, scope)
        ledger = Ledger(Path(binding.workspace))
        with ledger.locked(wait=True):
            state = ledger.read()
            receiver_read.validate_pilot_journal(state, binding)
            if installed is not None:
                from factory.database.sqlite.isolated_run_registry import Registry

                # Lock contention is not a send. Only this exact command may now write.
                # A stale claim must never reject another execution's uncertain delivery.
                run, _ = installed
                assert run.copy_grant is not None  # Verified by the installed receiver scope.
                run.copy_grant.verify()
                Registry(ledger.root).begin_answer_delivery(run, command)
            try:
                require(not (directory / "stop.json").exists(), "Run was stopped before answer")
                recorded = record_pilot_answer_locked(ledger, state, command)
            except Invalid as exc:
                return receiver_records.AnswerDelivery(
                    command_id=command.command_id, state="rejected", reason=str(exc)
                )
        require(
            recorded["dispatch_id"] == command.dispatch_id and recorded["epoch"] == command.epoch,
            "Ledger answer belongs to another worker attempt",
        )
        return receiver_records.AnswerDelivery(command_id=command.command_id, state="unknown")


def deliver_private_answer(
    directory: Path,
    scope: WorkerScope,
    command_id: str,
    *,
    installed: tuple[Run, Binding] | None,
) -> receiver_records.AnswerDelivery:
    require(receiver_records.RECEIPT_ID.fullmatch(command_id), "Invalid answer command identity")
    path = directory / f"answer-command-{command_id}.json"
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
        "Unsafe private answer command",
    )
    command = AnswerCommand.model_validate_json(path.read_bytes())
    require(command.command_id == command_id, "Stored answer command identity differs")
    reply = managed_answer(directory, scope, command, installed=installed)
    if read_binding(directory).opensandbox:
        path.unlink(missing_ok=True)
    return reply


def ask(root: Path, text: str, *, final_failure: bool = False) -> Question:
    directory = control_directory()
    require(directory is not None, "Owner questions require a managed Implement")
    assert directory is not None
    require(text.strip(), "An owner question must not be blank")
    ledger = Ledger(root)
    with lock(directory / "receiver.lock", wait=True), ledger.locked():
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        binding = read_binding(directory)
        state = receiver_read.journal(root, binding)
        require(state and state["status"] == "active", "Need the active Implement journal")
        assert state is not None
        purpose: Literal["choice", "final-failure"] = "final-failure" if final_failure else "choice"
        if previous := state.get("isolated_question"):
            require(
                previous["text"] == text and previous.get("purpose", "choice") == purpose,
                "A question is already open for this run",
            )
            return Question.model_validate(previous)
        require(not state.get("pause_reason"), "Resume the manual pause before asking the owner")
        require(
            all(
                attempt["status"] not in {"reserved", "running", "unknown"}
                for attempt in state["nodes"].values()
            ),
            "Resolve outstanding assignments before pausing for the owner",
        )
        opened_at = time.time()
        question = Question(
            id="question-" + uuid.uuid4().hex[:12], text=text, purpose=purpose, opened_at=opened_at
        )
        state["isolated_question"] = {
            "id": question.id,
            "text": question.text,
            "purpose": question.purpose,
            "opened_at": opened_at,
        }
        state["pause_reason"] = text
        ledger.save(state, "isolated_question", request_id=question.id, reason=text)
        return question


def record_isolated_answer(directory: Path, binding: Binding, answer: Answer) -> bool:
    root = Path(binding.workspace)
    ledger = Ledger(root)
    with lock(directory / "receiver.lock", wait=True), ledger.locked():
        if (directory / "stop.json").exists():
            return False
        state = receiver_read.journal(root, binding)
        if state is None or state["status"] != "active":
            return False
        question = state.get("isolated_question")
        if question is None or question["id"] != answer.question:
            return False
        if answer.authorize_failure:
            require(
                question.get("purpose") == "final-failure", "Question did not ask to close the run"
            )
            state.setdefault("isolated_failure_authorizations", []).append(answer.question)
        del state["isolated_question"]
        del state["pause_reason"]
        state.setdefault("isolated_answers", {})[answer.question] = answer.text
        ledger.save(state, "isolated_answer", request_id=answer.question)
        return True


def remote_grant(
    directory: Path, resource_id: str, start_attempt_id: str, dispatch: str, expected_digest: str
) -> None:
    require(
        len(dispatch) == 32 and all(x in "0123456789abcdef" for x in dispatch),
        "Invalid worker request ID",
    )
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        receipt = receiver_read.start_receipt(directory)
        require(
            binding.worker_scope is None
            and binding.resource_id == resource_id
            and binding.start_attempt_id == start_attempt_id
            and receipt
            == receiver_records.StartReceipt(
                run_id=binding.run_id, resource_id=resource_id, start_attempt_id=start_attempt_id
            ),
            "Remote worker grant differs from the current start receipt",
        )
        _write_worker_grant(directory, binding, dispatch, expected_digest)


def _write_worker_grant(
    directory: Path,
    binding: Binding,
    dispatch: str,
    expected_digest: str,
    *,
    expected_pool: str | None = None,
) -> None:
    require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
    file = directory / "leases" / f"{dispatch}.request"
    require(not file.is_symlink(), "Invalid worker request file")
    request = Lease.model_validate_json(file.read_bytes())
    require(
        request.run_id == binding.run_id
        and request.dispatch == dispatch
        and (expected_pool is None or request.pool == expected_pool)
        and request.fingerprint() == expected_digest,
        "Worker request changed before grant delivery",
    )
    grant = file.with_suffix(".granted")
    require(not grant.is_symlink(), "Invalid worker grant file")
    if grant.is_file():
        require(Lease.model_validate_json(grant.read_bytes()) == request, "Worker grant changed")
    else:
        atomic_json(grant, request.model_dump())


def worktree_grant(directory: Path, ticket: WorkerTicket) -> WorkerTicket:
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        require(
            binding.worker_scope is not None and binding_rules.programmatic(binding),
            "Worker grant differs from the current start identity",
        )
        assert binding.worker_scope is not None
        request = Lease.model_validate_json(
            relative(directory, f"leases/{ticket.dispatch_id}.request").read_bytes()
        )
        require(
            worker_ticket(binding.worker_scope, request) == ticket, "Worker grant was exchanged"
        )
        if request.task_copy is not None:
            from factory.database.sqlite.isolated_run_registry import Registry
            from factory.isolated_runs.task_result import verify_dispatch

            root = Path(binding.workspace)
            with use_environment(binding_rules.bound_environment(directory, binding)):
                state = receiver_read.journal(root, binding)
                require(
                    state is not None and state.get("parallel_worktree"), "Unqualified task copy"
                )
                assert state is not None
                verify_dispatch(
                    directory,
                    Registry(root).get(binding.run_id),
                    state,
                    request.task_copy,
                    ticket.dispatch_id,
                )
        receiver_read.require_sandbox_start(directory, binding, ticket.scope)
        _write_worker_grant(
            directory, binding, ticket.dispatch_id, ticket.fingerprint, expected_pool=ticket.pool
        )
    return ticket


def worktree_confirm(directory: Path, confirmation: WorkerConfirmation) -> WorkerConfirmation:
    ticket, expected = confirmation.ticket, confirmation.binding
    with (
        lock(directory / "receiver.lock", wait=True),
        use_environment({**settings(), CONTROL: str(directory)}),
    ):
        binding = read_binding(directory)
        require(binding.worker_scope is not None, "Worker confirmation lacks a Runtime binding")
        assert binding.worker_scope is not None
        receiver_read.require_sandbox_start(directory, binding, ticket.scope)
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        state = receiver_read.journal(Path(binding.workspace), binding)
        require(state is not None and state["status"] == "active", "No active worker journal")
        assert state is not None
        leases = directory / "leases"
        grant = leases / f"{ticket.dispatch_id}.granted"
        path = leases / f"{ticket.dispatch_id}.bound"
        require(not grant.is_symlink() and not path.is_symlink(), "Unsafe worker confirmation")
        lease = Lease.model_validate_json(grant.read_bytes())
        require(
            worker_ticket(binding.worker_scope, lease) == ticket,
            "Worker confirmation differs from its grant",
        )
        if lease.task_copy is not None:
            require(
                lease.task_copy.node == expected.node_id
                and lease.task_copy.generation == expected.generation,
                "Worker confirmation belongs to another task generation",
            )
        if lease.review_id is not None:
            require(
                any(
                    item.binding == expected and item.status == "active"
                    for item in receiver_read.managed_review_evidence(
                        Path(binding.workspace), state, ticket.scope, [lease]
                    )
                ),
                "Worker confirmation differs from the bound Review attempt",
            )
        else:
            node = next(
                (node for node in state["graph"]["nodes"] if node["id"] == expected.node_id), None
            )
            attempt = state["nodes"].get(expected.node_id)
            require(
                node is not None
                and attempt is not None
                and attempt["status"] == "running"
                and attempt.get("dispatch_id") == ticket.dispatch_id
                and attempt.get("handle") == expected.handle
                and state.get("epochs", {}).get(agent_key(node), 0) == expected.generation,
                "Worker confirmation differs from the bound attempt",
            )
        if path.is_file():
            require(
                WorkerConfirmation.model_validate_json(path.read_bytes()) == confirmation,
                "Worker confirmation changed",
            )
        else:
            atomic_json(path, confirmation.model_dump(mode="json"))
    return confirmation


def question_expiry(directory: Path, command: QuestionExpiry) -> ExpiryReceipt:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    ledger = Ledger(root)
    with lock(directory / "receiver.lock", wait=True), ledger.locked(wait=True):
        require(
            read_binding(directory) == binding
            and binding.answer_timeout is not None
            and binding.resource_id is not None
            and (binding.run_id, binding.start_attempt_id)
            == (command.run_id, command.start_attempt_id),
            "Question expiry belongs to another receiver binding",
        )
        path = directory / f"expiry-{command.command_id}.json"
        if path.is_file():
            prior = ExpiryReceipt.model_validate_json(path.read_bytes())
            require(prior.command == command, "Question expiry command changed")
            return prior
        marker = directory / "stop.json"
        if marker.is_file():
            applied = json.loads(marker.read_bytes()).get("expiry") == command.command_id
        else:
            require(
                receiver_read.start_receipt(directory)
                == receiver_records.StartReceipt(
                    run_id=binding.run_id,
                    resource_id=str(binding.resource_id),
                    start_attempt_id=command.start_attempt_id,
                ),
                "Question expiry awaits the original start receipt",
            )
            state = receiver_read.journal(root, binding)
            require(state is not None, "Question expiry awaits its Runtime journal")
            assert state is not None
            applied = False
            if receiver_read.result_from_state(state) is None:
                if command.kind == "worker":
                    applied = pilot_question_is_open(
                        state, command.question_id, command.dispatch_id, command.epoch
                    )
                else:
                    current = state.get("isolated_question")
                    applied = (
                        current is not None
                        and current["id"] == command.question_id
                        and command.dispatch_id == binding.start_attempt_id
                        and command.epoch == 0
                    )
            if applied:
                # The marker is the ordinary stop boundary. If the receipt is lost,
                # its command identity still proves which stop won.
                atomic_json(marker, {"reason": TIMEOUT_REASON, "expiry": command.command_id})
        receipt = ExpiryReceipt(command=command, applied=applied)
        atomic_json(path, receipt.model_dump(mode="json"))
        return receipt


def run_detached_check(directory: Path, execution_id: str) -> None:
    from factory.logging_config import diagnostic_operation
    from factory.runtime.run_journal import RunJournal

    binding = read_binding(directory)
    scope = binding.worker_scope
    assert scope is not None
    receiver_read.require_sandbox_start(directory, binding, scope)
    with (
        use_environment(binding_rules.bound_environment(directory, binding)),
        diagnostic_operation(binding.workspace, "_check-worker"),
    ):
        command_worker.supervise(RunJournal(binding.workspace), execution_id)
