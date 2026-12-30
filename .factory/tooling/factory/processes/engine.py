"""Resolve and commit one transition of a pinned standalone process."""

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from functools import lru_cache
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from pydantic_graph import Graph

from factory.database.port import process_work
from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_lock
from factory.dependency_graph import run_program
from factory.graphs.definition import load
from factory.graphs.program import compile_program
from factory.maintenance import reservation
from factory.paths import PACKAGE
from factory.processes.records import (
    Attempt,
    PlanningPredecessor,
    Process,
    ProcessRun,
    ProcessState,
    command_identity,
)
from factory.processes.records import (
    identifier as identifier,
)
from factory.processes.routing import Offer as Offer
from factory.processes.routing import active as active
from factory.processes.routing import offer as offer
from factory.processes.routing import register as register
from factory.project.profile_io import bound_project_locations
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require


@lru_cache(maxsize=32)
def program(entry: Process, definitions: tuple[tuple[str, str], ...]) -> Graph:
    from factory.processes import decompose, improvement_run, planning, retro_run
    from factory.review import graph as review_graph

    registries = {
        "code-review": review_graph.operations,
        "planning": planning.operations,
        "meta-retro": retro_run.operations,
        "self-improvement": improvement_run.operations,
        "decompose": decompose.operations,
    }
    return compile_program(entry, dict(definitions), registries[entry](), batch=False)


def resolve(run: ProcessRun) -> Offer:
    try:
        selected = cast(
            Offer,
            run_program(program(run.process, tuple(sorted(run.definitions.items()))), inputs=run),
        )
    except Invalid as exc:
        return Offer("hold", reason=str(exc))
    if selected.action == "prepare-publication" and run.state.phase != "approved":
        return Offer(
            "hold",
            reason="Independent approval of the current candidate is required before publication",
        )
    if selected.action == "publish" and run.state.phase != "install_ready":
        return Offer("hold", reason="An owned prepared publication is required before installation")
    return selected


def handlers() -> dict[str, str]:
    tooling = PACKAGE
    return {
        path.relative_to(tooling).as_posix(): digest(path.read_bytes())
        for folder in ("graphs", "processes", "planning", "decompose", "review", "gates", "project")
        for path in (tooling / folder).rglob("*.py")
    } | {
        name: digest((tooling / name).read_bytes())
        for name in (
            "dependency_graph.py",
            "file_reader.py",
            "runtime/workflow_core.py",
            "runtime/knowledge/retune.py",
            "runtime/teacher.py",
            "runtime/scheduling/teacher_dispatch.py",
            "runtime/commands/process.py",
            "database/sqlite/sqlite_process_repository.py",
        )
    }


def start(
    root: Path,
    process: Process,
    key: str,
    subject: dict[str, Any],
    definition_dir: Path,
    *,
    definitions: dict[str, str] | None = None,
) -> ProcessRun:
    require(key.strip(), "Need a stable intake request")
    run_id = identifier(process, key)
    repo = current_database().processes
    with reservation(root):
        docs = definitions if definitions is not None else load(definition_dir, process)
        program(process, tuple(sorted(docs.items())))
        run = ProcessRun(
            run_id=run_id,
            process=process,
            subject=subject,
            definitions=docs,
            handlers=handlers(),
            state=ProcessState(phase="intake"),
            revision=0,
        )
        return repo.create(root, run)


def inspect_status(
    root: Path, run: ProcessRun, event: str | None, *, changed: bool | None = None
) -> dict[str, Any]:
    locations = bound_project_locations(root)
    result = status(run, changed=changed)
    result["project"] = locations.project.local_id if locations else str(root)
    result["last_evidence"] = {"event": event, "revision": run.revision}
    return result


def list_open(root: Path, process: Process) -> dict[str, Any]:
    current = handlers()
    locations = bound_project_locations(root)
    return {
        "project": locations.project.local_id if locations else str(root),
        "process": process,
        "runs": [
            inspect_status(root, run, event, changed=current != run.handlers)
            for run, event in current_database().inspect_processes(root, process)
        ],
    }


def status(run: ProcessRun, *, verify: bool = True, changed: bool | None = None) -> dict[str, Any]:
    if changed is None:
        changed = verify and handlers() != run.handlers
    permitted = (
        Offer(run.state.terminal)
        if run.state.terminal
        else Offer("restore_handlers")
        if changed or not verify
        else resolve(run)
    )
    active = run.state.attempts.get(permitted.action, [])
    actual = active[-1] if active else None
    action = permitted.action
    if run.state.terminal:
        action = run.state.terminal
    elif run.state.paused and not changed:
        action = "resume"
    elif actual and actual.status in {"reserved", "unknown"}:
        action = "reconcile"
    elif actual and actual.status == "running":
        action = "continue"
    step = (
        "packet"
        if action == "continue"
        else "status"
        if action in {"reconcile", "restore_handlers", "hold"}
        else "history"
        if run.state.terminal
        else "claim"
        if permitted.role and action == permitted.action
        else action
    )
    if permitted.action == "planning" and action == "planning":
        step = "status"
    prefix = "review" if run.process == "code-review" else run.process
    if run.process == "code-review":
        step = "history" if run.state.terminal else "status"
    command = [prefix, "run", step, "--run", run.run_id]
    if step == "packet" and actual is not None:
        command.extend(["--dispatch", actual.dispatch, "--handle", actual.handle or "HANDLE"])
    elif step not in {"history", "status"}:
        command.extend(["--request", "REQUEST_ID"])
    if step == "answer":
        command.extend(["--reference", "OWNER_REFERENCE", "--evidence", "ANSWER"])
    elif step == "review":
        command.extend(
            [
                "--actor",
                "COORDINATOR",
                "--basis",
                run.state.facts["candidate"]["sha256"],
                "--outcome",
                "approved",
                "--evidence",
                "ASSESSMENT",
                "--reference",
                "OWNER_APPROVAL",
                "--file",
                "APPROVED_PLAN",
            ]
        )
    elif step == "authorize-repair":
        command.extend(
            [
                "--actor",
                run.state.facts["reviewer"],
                "--allow",
                "PATH",
                "--reference",
                "REPAIR_AUTHORITY",
            ]
        )
    predecessor = run.subject.get("predecessor") if run.process == "planning" else None
    if step == "publish" and predecessor:
        command.extend(["--reference", "OWNER_TRANSFER_REFERENCE"])
    transfer = run.state.facts.get("transfer")
    if transfer is None and predecessor:
        transfer = {
            "predecessor_id": predecessor["run_id"],
            "successor_id": run.run_id,
            "outcome": run.state.terminal or "pending",
        }
    if run.state.terminal:
        reason = run.state.facts.get("reason")
    elif changed:
        reason = "Registered process handlers changed"
    else:
        reason = permitted.reason or run.state.paused or run.state.facts.get("reason")
    return {
        "run_id": run.run_id,
        "process": run.process,
        "revision": run.revision,
        "parent": run.subject.get("implement_parent"),
        "handlers_match": not changed if verify else None,
        "outstanding_work": process_work(run),
        "command": command,
        "alternatives": [
            [
                run.process,
                "run",
                "review",
                "--run",
                run.run_id,
                "--request",
                "REQUEST_ID",
                "--actor",
                "COORDINATOR",
                "--basis",
                run.state.facts["candidate"]["sha256"],
                "--outcome",
                "needs_work",
                "--evidence",
                "FINDINGS",
            ]
        ]
        if step == "review"
        else [],
        "phase": run.state.phase,
        "action": action,
        "node": permitted.action,
        "role": permitted.role,
        "paused": run.state.paused,
        "dispatch": actual.model_dump() if actual else None,
        "reason": (transfer or {}).get("reason") or reason,
        "terminal": run.state.terminal,
        **({"transfer": transfer} if transfer is not None else {}),
    }


def ticket(run: ProcessRun, dispatch: str | None) -> Attempt:
    for attempts in run.state.attempts.values():
        if attempts and attempts[-1].dispatch == dispatch:
            return attempts[-1]
    raise Invalid("Wrong process assignment ticket")


def claim(run: ProcessRun, selected: Offer, *, max_attempts: int = 3) -> dict[str, Any]:
    role = selected.role
    require(role is not None, "Step belongs to the coordinator or owner")
    assert role is not None
    attempts = run.state.attempts.setdefault(selected.action, [])
    if attempts and attempts[-1].status not in {"failed", "done"}:
        prior = attempts[-1]
        return {"action": "reconcile", **prior.model_dump()}
    spent = (
        sum(attempt.status == "failed" for attempt in attempts)
        if run.process == "planning"
        else len(attempts)
    )
    require(spent < max_attempts, "Assignment attempt budget exhausted")
    new = Attempt(node=selected.action, role=role, dispatch=uuid4().hex, number=len(attempts) + 1)
    attempts.append(new)
    return {"action": "spawn", **new.model_dump()}


def confirm_not_sent(
    run: ProcessRun, selected: Offer, dispatch: str | None, evidence: str | None
) -> dict[str, Any]:
    attempt = active(run, selected.action, dispatch)
    require(
        attempt.status in {"unknown", "reserved"} and not attempt.handle and evidence,
        "Confirm this original ticket was not dispatched",
    )
    require(
        not attempt.evidence or attempt.evidence[-1].get("transport") != "not-sent",
        "Dispatch already authorized; reconcile its outcome",
    )
    attempt.status = "reserved"
    attempt.evidence.append({"transport": "not-sent", "evidence": evidence})
    return {"action": "spawn", **attempt.model_dump()}


type Effect = Callable[[ProcessRun, Offer], dict[str, Any]]


def process_lock(root: Path, run_id: str) -> AbstractContextManager[None]:
    return storage_lock(
        root,
        ".factory/memory/process-locks/" + graph_identity(run_id) + ".lock",
        review=run_id.startswith("code-review-"),
        wait=True,
    )


def change(
    root: Path,
    process: Process,
    run_id: str,
    key: str,
    event: str,
    inputs: object,
    apply: Effect,
    *,
    reconcile_dispatch: bool = False,
) -> dict[str, Any]:
    require(key.strip(), "Need a stable request ID")
    repo = current_database().processes
    fingerprint = command_identity(event, inputs)
    with reservation(root), process_lock(root, run_id), ExitStack() as locks:
        run = repo.get(root, run_id)
        require(run.process == process, "Run belongs to another process")
        if (previous := repo.receipt(root, run_id, key, fingerprint)) is not None:
            planning_claim = process == "planning" and event == "claim"
            if (planning_claim or reconcile_dispatch) and previous.get("action") == "spawn":
                attempt = next(
                    a
                    for a in run.state.attempts[previous["node"]]
                    if a.dispatch == previous["dispatch"]
                )
                reply = {**previous, **attempt.model_dump(), "action": "reconcile"}
                if planning_claim:
                    reply["receipt"] = previous
                return reply
            return previous
        reopened = (
            run.state.terminal == "completed"
            and process == "code-review"
            and event in {"reintake", "question", "raise-depth"}
        )
        require(not run.state.terminal or reopened, "Process run is closed")
        if event not in {"cancel", "stopped"}:
            require(handlers() == run.handlers, "Registered process handlers changed")
        if event not in {"resume", "cancel", "stopped"}:
            require(not run.state.paused, "Process is paused")
        prior = graph_identity(run.state.facts) if reopened else None
        source = None
        if process == "planning" and event == "publish" and "predecessor" in run.subject:
            from factory.processes.planning import finish_transfer

            predecessor = PlanningPredecessor.model_validate(run.subject["predecessor"])
            # The source existed before the successor was created. Locks follow this order
            # toward older runs, so another successor cannot close the same source here.
            locks.enter_context(process_lock(root, predecessor.run_id))
            assert isinstance(inputs, dict)
            result, source = finish_transfer(
                root,
                run,
                resolve(run),
                repo.get(root, predecessor.run_id),
                predecessor,
                inputs.get("reference"),
            )
        else:
            # Cessation and cancellation use recorded state, even after handler drift.
            selected = Offer(event) if event in {"cancel", "stopped"} else resolve(run)
            result = apply(run, selected)
        if reopened:
            if graph_identity(run.state.facts) == prior:
                return result
            run.state.terminal = None
            run.state.phase = "intake"
        if source is None:
            repo.save(root, run, key, fingerprint, event, result)
        else:
            repo.save(root, run, key, fingerprint, event, result, predecessor=source)
        return result
