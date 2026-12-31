"""Runner-side receiver reviews."""

import json
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from factory.database.provider import current_database
from factory.environment import settings
from factory.isolated_runs import receiver_prepare, receiver_read
from factory.isolated_runs.binding import (
    Binding,
    control_directory,
    mutation,
    read_binding,
    require_worker_confirmation,
)
from factory.processes.records import Attempt, ProcessRun
from factory.review.review_run import ManagedReviewJob, ManagedReviewOwner, cancel_managed_review
from factory.runtime.contracts import (
    State,
)
from factory.runtime.implement_runtime import (
    AttemptAddress,
    worker_report_ingress,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import (
    digest,
    graph_identity,
    lock,
    require,
)


def managed_review_pending(
    root: Path, state: State, *, native_recovery: Path | None = None
) -> bool:
    ids = receiver_read.managed_review_ids(state)
    if native_recovery is None:
        return _review_effects_pending(root, ids)
    from factory.isolated_runs.macos_worker import review_launch_recorded
    from factory.review.review_run import native_review_unlaunched

    owners = owned_reviews(state)
    linked = state.get("review_bindings", {})

    def resumable(run: ProcessRun, worker: Attempt) -> bool:
        owner = owners.get(run.run_id)
        accepted = linked.get(owner.node_id) if owner is not None else None
        return bool(
            owner is not None
            and accepted is not None
            and accepted.get("review_id") == run.run_id
            and native_review_unlaunched(root, run, owner, worker)
            and not review_launch_recorded(native_recovery, worker.dispatch)
        )

    return _review_effects_pending(root, ids, resumable=resumable)


def _review_effects_pending(
    root: Path,
    review_ids: set[str],
    *,
    resumable: Callable[[ProcessRun, Attempt], bool] | None = None,
) -> bool:
    processes = current_database().processes
    for review_id in review_ids:
        run = processes.get(root, review_id)
        if (
            run.state.facts.get("executing")
            or run.state.facts.get("followup_executing")
            or any(
                worker.status in {"reserved", "running", "unknown"}
                and (resumable is None or not resumable(run, worker))
                for attempts in run.state.attempts.values()
                for worker in attempts
            )
        ):
            return True
    return False


def _stop_managed_reviews(root: Path, parent: str, review_ids: set[str]) -> None:
    """Reconcile only existing Review effects after the scoped owner stop is recorded."""
    from factory.isolated_runs.linux_supervisor import supervisor_request
    from factory.review import review_run

    environment = settings()
    socket = environment.get("FACTORY_LINUX_SUPERVISOR_SOCKET")
    uid = environment.get("FACTORY_LINUX_SUPERVISOR_UID")
    control = control_directory()
    binding = read_binding(control) if control is not None else None
    for review_id in review_ids:
        run = current_database().processes.get(root, review_id)
        for attempts in run.state.attempts.values():
            for attempt in attempts:
                if attempt.status not in {"reserved", "running", "unknown"}:
                    continue
                job = review_run.managed_review_worker(root, parent, review_id, attempt.dispatch)
                require(job is not None, "Review worker identity is unknown")
                assert job is not None
                address, worker = job
                if control is not None and binding is not None and binding.native_local:
                    from factory.isolated_runs.macos_worker import stop_review

                    stop_review(
                        root,
                        Ledger(root).read(),
                        control,
                        binding,
                        address,
                        review_run.managed_review_submission(address),
                    )
                    continue
                if not any("managed_create" in fact for fact in worker.evidence):
                    review_run.managed_review_checkpoint(
                        root,
                        address,
                        "unstarted",
                        {"proof_id": graph_identity([asdict(address), "stopped-before-create"])},
                    )
                    continue
                if not socket or not uid:
                    continue
                operation = (
                    "prompt"
                    if any("managed_prompt" in row for row in worker.evidence)
                    else "create"
                )
                operation_key = address.operation(operation)
                physical = asdict(
                    AttemptAddress(
                        address.parent,
                        address.transport_node,
                        address.dispatch,
                        operation_key,
                        address.handle,
                        address.generation,
                    )
                )
                try:
                    proof = supervisor_request(
                        Path(socket), int(uid), {"action": "stop", "attempt": physical}
                    )
                    if not isinstance(proof, dict) or not isinstance(proof.get("proof_id"), str):
                        continue
                    release = supervisor_request(
                        Path(socket), int(uid), {"action": "release", "attempt": physical}
                    )
                except OSError, ValueError:
                    continue
                if release == {"released": True}:
                    review_run.managed_review_checkpoint(
                        root,
                        address,
                        "sealed",
                        {
                            "proof_id": proof["proof_id"],
                            "operation_key": operation_key,
                            "stop": True,
                        },
                    )


def owned_reviews(state: State) -> dict[str, ManagedReviewOwner]:
    cycle = state.get("final_review")
    if cycle is None or cycle["launch"] != "auto":
        return {}
    owners: dict[str, ManagedReviewOwner] = {}
    for node_id, binding in state.get("review_bindings", {}).items():
        owner = ManagedReviewOwner(
            state["run_id"], node_id, binding["snapshot_id"], binding["obligations"]
        )
        require(
            binding["key"] == owner.key
            and binding.get("review_id", owner.review_id) == owner.review_id,
            "Owned Review differs from its parent binding",
        )
        owners[owner.review_id] = owner
    for event in state["events"]:
        if (
            event["event"] == "review_reserved"
            and (event_node := event.get("node"))
            and (snapshot := event.get("review_snapshot_id"))
            and (obligations := event.get("review_obligations"))
        ):
            owner = ManagedReviewOwner(state["run_id"], event_node, snapshot, obligations)
            require(event.get("request_id") == owner.key, "Reserved Review differs from its parent")
            owners[owner.review_id] = owner
    return owners


def settle_owned_reviews(root: Path, state: State, reason: str, *, native_local: bool) -> bool:
    from factory.review.review_run import recover_managed_review_checks

    repository = current_database().processes
    owners = owned_reviews(state)
    review_ids = {review_id for review_id in owners if repository.exists(root, review_id)}
    if _review_effects_pending(root, review_ids):
        _stop_managed_reviews(root, state["run_id"], review_ids)
        if native_local:
            for review_id in sorted(review_ids):
                recover_managed_review_checks(root, owners[review_id], stopping=True)
        if _review_effects_pending(root, review_ids):
            return False
    for review_id in sorted(review_ids):
        cancel_managed_review(root, owners[review_id], review_id, reason)
    return True


def _retain_review_usage(
    ledger: Ledger, address: AttemptAddress, role: str, profile: dict[str, object], usage: object
) -> None:
    if not isinstance(usage, dict):
        return
    with ledger.locked(wait=True):
        state = ledger.read()
        if any(
            event["event"] == "managed_review_usage"
            and event.get("dispatch_id") == address.dispatch_id
            for event in state["events"]
        ):
            return
        ledger.save(
            state,
            "managed_review_usage",
            node=address.node_id,
            dispatch_id=address.dispatch_id,
            role=role,
            handle=address.handle,
            connection=profile["connection"],
            model=profile["model"],
            effort=profile["effort"],
            managed_acpx_usage=usage,
        )


def _review_tool_fields(
    job: ManagedReviewJob,
    info: dict[str, object],
    evidence: list[dict[str, object]],
    *,
    bound: bool,
) -> dict[str, object]:
    from factory.isolated_runs.linux_supervisor import ReviewToolBinding

    enabled = info.get("factory_tool_enabled") is True and info["connection"] in (
        "codex-pilot",
        "image-acp",
    )
    fields: dict[str, object] = {}
    if enabled:
        tool = ReviewToolBinding(job.review_id, job.node, job.role, job.dispatch, job.handle)
        tool.validate(job.transport_node, job.dispatch)
        fields = {"tool_enabled": True, "review_tool": asdict(tool)}
        require(
            not bound
            or all(
                any(key in row for row in evidence) for key in ("managed_create", "managed_show")
            ),
            "Bound Review session has no original transport evidence",
        )
    for row in evidence:
        for step in ("create", "show", "set-effort", "prompt"):
            key = f"managed_{step}"
            if key in row:
                saved = row[key]
                require(
                    isinstance(saved, dict)
                    and saved.get("tool_enabled", False) == enabled
                    and saved.get("review_tool") == fields.get("review_tool"),
                    "Recorded Review launch uses a different transport binding",
                )
    return fields


def _review_reply_instruction(job: ManagedReviewJob, action: str, *, tool_enabled: bool) -> str:
    if tool_enabled:
        return (
            'Call factory_dispatch with {"action":"submit_review","value":<your JSON reply>}. '
            "The bound tool supplies the assignment address. Correct rejected replies on this ticket. "
        )
    return (
        "Write its JSON result to a temporary file, then invoke "
        f".factory/tooling/bin/cli review run {action} --run {job.review_id} --id {job.node} "
        f"--dispatch {job.dispatch} --handle {job.handle} --input FILE. "
    )


def _require_local_review_parent(ledger: Ledger, review_id: str) -> ManagedReviewOwner:
    state = ledger.read()
    owner = owned_reviews(state).get(review_id)
    reason = "Review job does not belong to the current local candidate"
    require(owner is not None and state["status"] == "active", reason)
    assert owner is not None
    accepted = state.get("review_bindings", {}).get(owner.node_id)
    require(accepted is not None and accepted.get("review_id") == review_id, reason)
    return owner


def recover_local_reviews(ledger: Ledger, directory: Path, binding: Binding) -> None:
    from factory.isolated_runs.macos_worker import recover_review
    from factory.review import review_run

    root = ledger.root
    processes = current_database().processes
    state = ledger.read()
    linked_reviews = {
        review_id
        for binding in state.get("review_bindings", {}).values()
        if (review_id := binding.get("review_id")) is not None
    }
    for review_id in sorted(linked_reviews):
        owner = _require_local_review_parent(ledger, review_id)
        review_run.recover_managed_review_checks(root, owner)
        child = processes.get(root, review_id)
        for attempts in child.state.attempts.values():
            for attempt in attempts:
                if attempt.status not in {"running", "unknown"}:
                    continue
                linked = review_run.managed_review_worker(
                    root, owner.run_id, review_id, attempt.dispatch
                )
                require(linked is not None, "Review recovery lacks the linked assignment")
                assert linked is not None
                job, _ = linked
                recover_review(ledger, directory, binding, job)


def drive_local_review(
    ledger: Ledger, directory: Path, binding: Binding, review_id: str
) -> Literal["progress", "waiting", "held"]:
    from factory.isolated_runs.macos_worker import drive_review
    from factory.review import review_run

    owner = _require_local_review_parent(ledger, review_id)
    require(owner.run_id == binding.run_id, "Review belongs to another local Runtime")
    job = review_run.managed_review_job(ledger.root, binding.run_id, review_id)
    if job is None:
        return "held"
    require(
        _require_local_review_parent(ledger, review_id) == owner
        and job.parent == owner.run_id
        and job.snapshot_id == owner.snapshot_id,
        "Review assignment differs from the current local candidate",
    )
    return drive_review(ledger, directory, binding, job, review_run.managed_review_submission(job))


def drive_linux_review(
    ledger: Ledger,
    directory: Path,
    supervisor: tuple[Path, int, dict[str, object]],
    review_id: str,
) -> Literal["progress", "waiting", "held"]:
    from factory.isolated_runs.linux_supervisor import supervisor_request
    from factory.review import review_run

    root = ledger.root
    bound_runtime = read_binding(directory)
    path, uid, info = supervisor
    job = review_run.managed_review_job(root, ledger.read()["run_id"], review_id)
    if job is None:
        return "held"
    config = ledger.read()["config"]
    receiver_prepare.validate_review_route(
        config,
        job.role,
        (info["connection"], info["model"], info["effort"]),
        environment="Shared" if bound_runtime.mode == "shared" else "Docker",
    )
    worker = review_run.managed_review_state(root, job)
    tool_fields = _review_tool_fields(job, info, worker.evidence, bound=worker.handle is not None)

    def address(step: str) -> AttemptAddress:
        return AttemptAddress(
            job.parent,
            job.transport_node,
            job.dispatch,
            job.operation(step),
            job.handle,
            job.generation,
        )

    def step_result(
        step: str, operation: str, prompt: str | None = None
    ) -> dict[str, object] | None:
        attempt = asdict(address(operation))
        intent = {
            "operation_key": job.operation(operation),
            "prompt_sha256": digest(prompt.encode("utf-8")) if prompt is not None else None,
            **tool_fields,
        }
        worker = review_run.managed_review_state(root, job)
        if {f"managed_{step}": intent} not in worker.evidence:
            with mutation(root):
                review_run.managed_review_checkpoint(root, job, step, intent)
                started = supervisor_request(
                    path,
                    uid,
                    {
                        "action": "start",
                        "attempt": attempt,
                        "step": step,
                        "prompt": prompt,
                        **tool_fields,
                    },
                )
                require(started == {"started": True}, "Review launch is unconfirmed")
        while not (directory / "stop.json").exists():
            if step == "prompt" and any(
                "managed_reply" in fact
                for fact in review_run.managed_review_state(root, job).evidence
            ):
                return None
            observed = supervisor_request(
                path, uid, {"action": "result", "attempt": attempt, "step": step}
            )
            require(isinstance(observed, dict), "Invalid Review supervisor observation")
            assert isinstance(observed, dict)
            if observed.get("state") == "returned":
                result = observed.get("value")
                require(
                    isinstance(result, dict)
                    and result.get("attempt") == attempt
                    and result.get("step") == step
                    and result.get("prompt_sha256") == intent["prompt_sha256"]
                    and result.get("tool_enabled", False) == tool_fields.get("tool_enabled", False)
                    and result.get("review_tool") == tool_fields.get("review_tool")
                    and type(result.get("exit_code")) is int,
                    "Review supervisor receipt differs from its operation",
                )
                assert isinstance(result, dict)
                return result
            require(observed.get("state") == "pending", "Review worker outcome is unconfirmed")
            time.sleep(0.5)
        return None

    def seal(operation: str) -> Literal["progress"]:
        attempt = asdict(address(operation))
        proof = supervisor_request(path, uid, {"action": "stop", "attempt": attempt})
        require(
            isinstance(proof, dict) and isinstance(proof.get("proof_id"), str),
            "Review worker cessation is unproved",
        )
        assert isinstance(proof, dict)
        released = supervisor_request(path, uid, {"action": "release", "attempt": attempt})
        require(released == {"released": True}, "Review worker release is unconfirmed")
        with lock(directory / "receiver.lock", wait=True):
            scope = read_binding(directory)
            require(scope == bound_runtime and scope.run_id == job.parent, "Review Runtime changed")
            _retain_review_usage(ledger, address(operation), job.role, info, proof.get("usage"))
            review_run.managed_review_checkpoint(
                root,
                job,
                "sealed",
                {
                    "proof_id": proof["proof_id"],
                    "operation_key": job.operation(operation),
                    "stop": (directory / "stop.json").exists(),
                },
            )
        return "progress"

    try:
        with mutation(root):
            run = current_database().processes.get(root, job.review_id)
            review_run.review_worker_slot(run, job.node, job.parent, job.dispatch)
    except ValueError as exc:
        if "QUEUED_CAPACITY" not in str(exc):
            raise
        return "waiting"

    worker = review_run.managed_review_state(root, job)
    if worker.handle is None:
        created = step_result("create", "create")
        if created is None or created["exit_code"] != 0:
            return seal("create")
        shown = step_result("show", "create")
        if shown is None or shown["exit_code"] != 0:
            return seal("create")
        details = json.loads(str(shown.get("stdout")))
        require(
            isinstance(details, dict)
            and details.get("name") == job.handle
            and details.get("cwd") == str(root)
            and isinstance(details.get("acpx"), dict)
            and details["acpx"].get("current_model_id") == info["model"],
            "Review session identity or model is unproved",
        )
        with mutation(root):
            review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})

    while True:
        if (directory / "stop.json").exists():
            worker = review_run.managed_review_state(root, job)
            return seal(
                "prompt" if any("managed_prompt" in row for row in worker.evidence) else "create"
            )
        try:
            require_worker_confirmation(
                job.parent, job.dispatch, job.node, job.handle, job.generation
            )
            break
        except ValueError as exc:
            if "QUEUED_CAPACITY" not in str(exc):
                raise
            time.sleep(0.5)

    worker = review_run.managed_review_state(root, job)
    if not any("managed_prompt" in fact for fact in worker.evidence):
        effort = step_result("set-effort", "prompt")
        if effort is None or effort["exit_code"] != 0:
            return seal("create")
    packet = review_run.managed_review_packet(root, job, tool_enabled=bool(tool_fields))
    action = review_run.managed_review_submission(job)
    contract = {
        "decision-submit": ".factory/skills/factory-code-review/references/review-decisions.md",
        "finish": ".factory/skills/factory-code-review/references/qa-and-reporting.md",
        "submit": ".factory/contracts/reviewer.md",
    }[action]
    instructions = (
        f"Read {contract} and follow the assigned standalone Review contract. "
        f"{_review_reply_instruction(job, action, tool_enabled=bool(tool_fields))}"
        "Use only the supplied evidence and the authorized workspace. "
        "Runtime applies the reply to the original Review process after physical cessation."
    )
    prompt = instructions + "\n\n" + json.dumps(packet, sort_keys=True, ensure_ascii=False)
    with worker_report_ingress(
        ledger,
        address("prompt"),
        Path(str(info["report_socket"])),
        worker_uid=int(str(info["worker_uid"])),
        worker_gid=int(str(info["worker_gid"])),
        review_delivery=lambda request: review_run.managed_review_reply(root, job, request),
    ):
        step_result("prompt", "prompt", prompt)
    return seal("prompt")
