"""Issue and reconcile a specific Teacher assignment across coordinator processes."""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal, Never, cast
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError
from pydantic_graph import Graph, StepContext

from factory.database.sqlite.adapter import project_store, storage_directory, storage_lock
from factory.dependency_graph import run_program
from factory.graphs.program import Operations, compile_program
from factory.paths import MEMORY
from factory.processes.configuration import load_process_config
from factory.runtime import teacher
from factory.runtime.knowledge.teacher_job_repository import TeacherJobRepository
from factory.runtime.knowledge.teacher_models import (
    TeacherAssignment,
    TeacherAttempt,
    TeacherProfile,
)
from factory.runtime.workflow_core import Invalid, require


def ticket(key: str, number: int) -> str:
    return uuid5(NAMESPACE_URL, f"factory/teacher/{key}/{number}").hex


def current_ticket(key: str, event: TeacherAssignment) -> str:
    if event.attempts and event.attempts[-1].status != "stopped":
        return event.attempts[-1].dispatch_id
    return ticket(key, len(event.attempts) + 1)


@dataclass
class Request:
    action: Literal["claim", "bind", "release"]
    event: TeacherAssignment
    key: str
    dispatch: str
    value: str
    root: Path

    def attempt(self) -> TeacherAttempt | None:
        return next((a for a in self.event.attempts if a.dispatch_id == self.dispatch), None)


async def reserve(ctx: StepContext) -> dict[str, object]:
    req = cast(Request, ctx.inputs)
    require(not req.event.done and not req.event.waiting_for, "Teacher event is closed or waiting")
    require(req.action == "claim" and req.attempt() is None, "Teacher assignment already issued")
    require(req.dispatch == current_ticket(req.key, req.event), "Stale Teacher assignment ticket")
    profile: TeacherProfile = req.event.profile or teacher.launch_profile(
        load_process_config(
            req.root,
            req.root / ".factory/factory.yaml" if project_store(req.root) is None else None,
        )
    )
    req.event.attempts.append(TeacherAttempt(dispatch_id=req.dispatch))
    return {
        **profile,
        "action": "spawn" if profile["profile"].get("runner") != "acpx" else "prepare_acp",
        "dispatch_id": req.dispatch,
        "event_id": req.key,
    }


async def inspect(ctx: StepContext) -> dict[str, object]:
    req = cast(Request, ctx.inputs)
    attempt = req.attempt()
    require(attempt is not None, "Teacher assignment not found")
    assert attempt is not None
    return {
        "action": "reconcile",
        "event_id": req.key,
        "dispatch_id": attempt.dispatch_id,
        "handle": attempt.handle,
        "status": "done" if req.event.done else attempt.status,
        "ticket": current_ticket(req.key, req.event),
    }


async def reconcile(ctx: StepContext) -> dict[str, object]:
    req = cast(Request, ctx.inputs)
    require(
        not req.event.done and req.value.strip(), "Need an open Teacher event and observed evidence"
    )
    attempt = req.attempt()
    require(attempt is not None and attempt is req.event.attempts[-1], "Stale Teacher assignment")
    assert attempt is not None
    require(req.action in {"bind", "release"}, "Missing Teacher observation")
    if req.action == "bind":
        require(
            attempt.status != "stopped" and attempt.handle in (None, req.value),
            "Teacher handle mismatch",
        )
        attempt.handle, attempt.status = req.value, "running"
    else:
        require(attempt.evidence in (None, req.value), "Teacher reconciliation evidence changed")
        attempt.evidence, attempt.status = req.value, "stopped"
    return {
        "event_id": req.key,
        **attempt.model_dump(),
        "ticket": current_ticket(req.key, req.event),
    }


async def event_status(ctx: StepContext) -> dict[str, object]:
    req = cast(Request, ctx.inputs)
    return {
        "event_id": req.key,
        "action": "done" if req.event.done else "wait",
        "question": req.event.waiting_for,
    }


def reject(_: Request, reason: str) -> Never:
    raise Invalid(reason)


@lru_cache(maxsize=16)
def delivery_graph(entry: str, documents: tuple[tuple[str, str], ...]) -> Graph:
    decisions = {
        "teacher_event": {
            "observation": lambda r: r.action != "claim",
            "prior_assignment": lambda r: r.attempt() is not None,
            "waiting": lambda r: r.event.waiting_for is not None,
            "completed": lambda r: r.event.done,
            "claim": lambda r: r.action == "claim",
        }
    }
    actions = {
        "reserve_teacher": reserve,
        "inspect_teacher": inspect,
        "reconcile_teacher": reconcile,
        "wait_for_owner": event_status,
        "completed_event": event_status,
    }
    return compile_program(
        entry,
        dict(documents),
        Operations(
            actions, decisions, reject, inputs=dict.fromkeys([*actions, *decisions], Request)
        ),
        batch=False,
    )


def deliver(
    root: Path,
    key: str,
    requested: str | None,
    bind: list[str] | None,
    stopped: list[str] | None,
    jobs: TeacherJobRepository,
    *,
    automatic: bool = False,
) -> dict[str, object]:
    with storage_lock(root, f"{MEMORY}/teacher/write.lock", wait=True):
        event = teacher.read_event(root, key, jobs=jobs)
        teacher.require_checkout(root, event)
        if automatic:
            require(event.kind == "accept" and event.profile, "No pinned automatic Teacher profile")
            require(
                not event.attempts or event.automatic_dispatch == event.attempts[-1].dispatch_id,
                "Teacher event already has a manual assignment",
            )
        elif event.automatic_dispatch is not None:
            raise Invalid("Automatic Teacher dispatch belongs to the controlling Host")
        latest = event.attempts[-1].dispatch_id if event.attempts else ticket(key, 1)
        dispatch, value = bind or stopped or [requested or latest, ""]
        req = Request(
            "bind" if bind else "release" if stopped else "claim", event, key, dispatch, value, root
        )
        result = cast(
            dict[str, object],
            run_program(
                delivery_graph(event.graph_entry, tuple(sorted(event.definitions.items()))),
                inputs=req,
            ),
        )
        if result.get("action") not in {"reconcile", "wait", "done"}:
            if automatic:
                event.automatic_dispatch = dispatch
                event.automatic_block = None
            teacher.update_event(root, key, event, jobs=jobs)
        return result


def block_capture(
    root: Path,
    key: str,
    jobs: TeacherJobRepository,
    reason: str,
    proof: str | None = None,
) -> None:
    with storage_lock(root, f"{MEMORY}/teacher/write.lock", wait=True):
        event = teacher.read_event(root, key, jobs=jobs)
        if not event.done:
            event.automatic_block = reason
            if proof is not None:
                attempt = event.attempts[-1]
                require(attempt.dispatch_id == event.automatic_dispatch, "Foreign Teacher proof")
                attempt.evidence, attempt.status = proof, "stopped"
            teacher.update_event(root, key, event, jobs=jobs)


def capture(root: Path, key: str, jobs: TeacherJobRepository) -> None:
    from factory.isolated_runs.macos_worker import (
        check_codex_login,
        codex_executable,
        teacher_capture,
        validate_native_codex_profile,
    )
    from factory.isolated_runs.service import installed_native_path

    event = teacher.read_event(root, key, jobs=jobs)
    teacher.require_checkout(root, event)
    profile = event.profile
    require(profile is not None, "Configure Teacher for newly submitted runs")
    assert profile is not None
    model, effort = validate_native_codex_profile(profile["profile"], profile["model"])
    dispatch = current_ticket(key, event)
    directory = storage_directory(root, f"{MEMORY}/teacher/{dispatch}")
    prompt = teacher.capture_prompt(root, key, event)

    def qualify() -> str:
        search_path = installed_native_path(root)
        config = load_process_config(root)
        name = profile["profile_name"]
        require(
            config["_defaults"].get("teacher") == name and name in config["profiles"],
            f"Restore the archived Teacher profile '{name}' in the controlling installation",
        )
        require(
            teacher.launch_profile(config) == profile,
            f"Restore the pinned model and adapter for Teacher profile '{name}'",
        )
        executable = codex_executable(path=search_path)
        check_codex_login(executable, Path(executable).parent, path=search_path)
        return executable

    # Preflight first, before spending the durable assignment ticket.
    executable = qualify() if not (directory / "request.json").is_file() else ""
    result = deliver(root, key, dispatch, None, None, jobs, automatic=True)
    if result.get("action") not in {"spawn", "reconcile"}:
        return

    def bind(handle: str) -> None:
        deliver(root, key, None, [dispatch, handle], None, jobs, automatic=True)

    native = teacher_capture(
        directory,
        {"event": key, "dispatch": dispatch, "generation": event.generation},
        prompt,
        model,
        effort,
        lambda: executable,
        bind,
    )
    if native is None:
        block_capture(root, key, jobs, "Teacher worker outcome is unknown. Reconcile its receipt.")
        return
    proof = str(native["proof_id"])
    if native["status"] != "completed" or native.get("capture_error"):
        block_capture(root, key, jobs, "Teacher worker ended without a valid result.", proof)
        return
    try:
        raw = native.get("capture")
        require(isinstance(raw, str), "Teacher worker did not return a proposal decision")
        assert isinstance(raw, str)
        reply = teacher.CaptureReply.model_validate_json(raw)
        require(reply.reason.strip(), "Teacher worker omitted its reason")
        if reply.lesson is not None:
            require(reply.incident is not None, "Teacher worker omitted the proposal incident")
            teacher.propose(
                root,
                key,
                reply.lesson,
                reply.revision,
                reply.incident,
                jobs=jobs,
                dispatch_id=dispatch,
            )
        else:
            require(
                reply.incident is None and reply.revision is None, "Incomplete Teacher proposal"
            )
    except ValidationError:
        block_capture(root, key, jobs, "Teacher worker returned an invalid proposal format.", proof)
        return
    except Invalid as exc:
        block_capture(root, key, jobs, str(exc), proof)
        return
    teacher.complete(
        root, key, reason=reply.reason, jobs=jobs, dispatch_id=dispatch, cessation=proof
    )
