"""Read-side inspection of isolated resources and provider reachability."""

import time
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Queue
from subprocess import TimeoutExpired
from threading import Thread

from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs import worktree
from factory.isolated_runs.contracts import UNPROVED_RETIREMENT, Run
from factory.isolated_runs.docker import WORKSPACE, Container, DockerOwnershipError
from factory.isolated_runs.environment import Environment, Resource, sandbox_adapter
from factory.isolated_runs.hosts import HostTarget, connection_material
from factory.isolated_runs.observer import ObserverWorkspaceUnavailable
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxAccessError,
    OpenSandboxOwnershipError,
    SandboxResource,
)
from factory.isolated_runs.probe_deadline import probe_deadline
from factory.runtime.workflow_core import Invalid, require


def _utc(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")


def _resource(environment: Environment, run: Run) -> Resource | None:
    assert run.resource_id is not None
    if environment.sandbox is not None:
        resource = environment.sandbox.inspect(run.id, run.resource_id)
        if resource and (resource.image, resource.image_id, resource.platform) != (
            run.image,
            run.image_id,
            run.platform,
        ):
            raise OpenSandboxOwnershipError("OpenSandbox resource image binding differs")
        return resource
    if environment.engine is not None:
        container = environment.engine.inspect(run.id, run.resource_id)
        if container and container.image_id != run.image_id:
            raise OpenSandboxOwnershipError("Docker resource image binding differs")
        return container
    if run.mode == "shared":
        return environment.reconcile()
    path = worktree.inspect(environment.root, run)
    if path is not None and str(path) != run.resource_id:
        raise OpenSandboxOwnershipError("Worktree binding differs")
    return path


def _measure(root: Path, run: Run, replies: Queue[dict[str, object]]) -> None:
    layer = "provider"
    try:
        environment = Environment(root, run)
        current = _resource(environment, run)
        if current is None:
            replies.put({"probe": "unreachable", "probe_layer": layer})
            return
        if isinstance(current, Path):
            resource_state = "present"
            exit_code, oom = None, None
            provider_state = None
        else:
            status = current.status.lower()
            resource_state = {
                "running": "running",
                "pending": "starting",
                "created": "starting",
                "paused": "paused",
                "terminated": "stopped",
                "exited": "stopped",
                "failed": "stopped",
            }.get(status, "unknown")
            provider_state = status if resource_state != "unknown" else None
            exit_code = None if isinstance(current, SandboxResource) else current.exit_code
            oom = None if isinstance(current, SandboxResource) else current.oom_killed
        replies.put(
            {
                "resource_state": resource_state,
                "provider_state": provider_state,
                "exit_code": exit_code,
                "oom_killed": oom,
                "probe": "ok",
                "probe_layer": "provider",
            }
        )
        if not isinstance(current, Path) or run.prepared_at is None:
            return
        layer = "observer"
        replies.put({"probe_layer": layer, "probe": "not_checked"})
        observer = environment.observe(current, live=True)
        replies.put(
            {
                "probe_layer": layer,
                "probe": "ok",
                "receiver": observer.process,
                "last_event": observer.last_event,
                "last_progress_at": _utc(observer.last_progress_at)
                if observer.last_progress_at is not None
                else None,
                "active_commands": [
                    command.model_dump(mode="json") for command in observer.active_commands
                ],
                "routes": [
                    route.model_dump(mode="json", exclude={"provider_pause_ended"})
                    for route in observer.role_routes
                ],
            }
        )
    except TimeoutError, TimeoutExpired:
        replies.put({"probe": "timeout", "probe_layer": layer})
    except ObserverWorkspaceUnavailable:
        replies.put({"probe": "workspace_unavailable", "probe_layer": layer})
    except OpenSandboxAccessError:
        replies.put({"probe": "denied", "probe_layer": layer})
    except DockerOwnershipError, OpenSandboxOwnershipError, worktree.WorktreeOwnershipError:
        replies.put({"probe": "ownership_mismatch", "probe_layer": layer})
    except Invalid:
        replies.put(
            {
                "probe": "denied" if layer == "provider" and run.target else "unreachable",
                "probe_layer": layer,
            }
        )
    except OSError, ValueError:
        replies.put({"probe": "unreachable", "probe_layer": layer})
    finally:
        replies.put({})


def _assessment(run: Run, live: dict[str, object], checked_at: float) -> tuple[str, str, str]:
    if run.finished_at is not None:
        if run.owner_apply is not None and not run.owner_apply.confirmed:
            return "finished", "owner_apply_pending", "reconcile_apply"
        return (
            "finished",
            "registry_terminal",
            "retrieve" if run.result and run.result.accepted_sha else "inspect",
        )
    if live["probe"] in {"denied", "ownership_mismatch", "workspace_unavailable"}:
        return "unknown", str(live["probe"]), "inspect"
    if live["probe"] in {"unreachable", "stale", "timeout"}:
        return "unknown", str(live["probe"]), "recheck"
    if live["resource_state"] == "stopped" or live["receiver"] == "exited" and run.journal:
        return "interrupted", "runtime_or_resource_stopped", "inspect"
    if run.question is not None:
        return "waiting", "owner_question", "ask_owner"
    if live["resource_state"] == "paused":
        return "waiting", "resource_paused", "wait"
    routes = live.get("routes")
    if isinstance(routes, list):
        pauses = [route["provider_pause"] for route in routes if route.get("provider_pause")]
        if pauses:
            if any(pause.get("kind") == "authorization" for pause in pauses):
                return "waiting", "provider_authorization", "inspect"
            deadlines = [pause.get("resume_after") for pause in pauses]
            if None in deadlines:
                return "waiting", "provider_pause_without_deadline", "inspect"
            if any(deadline <= checked_at for deadline in deadlines):
                return "waiting", "provider_retry_due", "recheck"
            return "waiting", "provider_pause", "wait"
    active = live.get("active_commands")
    if isinstance(active, list):
        if any(command.get("overdue") for command in active):
            return "suspected_stall", "command_overdue", "inspect"
        if active:
            return "active", "command_running", "wait"
    if run.operation == "queue":
        return "waiting", "admission", "inspect" if run.admission_blocked else "wait"
    if run.create_intent and run.resource_id is None:
        return "unknown", "create_outcome", "recheck"
    if live["receiver"] == "alive" or run.operation == "preparation" and live["probe"] == "ok":
        return "active", "execution", "wait"
    return "unknown", "progress_unconfirmed", "recheck"


def _release_preview(run: Run) -> dict[str, dict[str, str]]:
    """Explain the first blocking check from Control evidence without issuing an effect."""
    preview = {"control_store": {"state": "retained", "reason": "Project result custody"}}
    if run.mode in {"shared", "worktree"}:
        preview["checkout"] = {"state": "retained", "reason": "Physical checkout is protected"}
    if run.terminal_input_id is not None:
        if run.finished_at is not None and run.reason is None:
            preview["terminal_transfer"] = {"state": "released", "reason": "Payloads reconciled"}
        else:
            preview["terminal_transfer"] = {
                "state": "held",
                "reason": run.reason
                or "Exact payload custody and release authority must be verified",
            }
    if run.mode != "container" or run.resource_id is None:
        return preview
    if run.finished_at is not None and run.cleanup_requested and not run.lost_resource:
        preview["runtime_resource"] = {"state": "released", "reason": "Exact absence confirmed"}
        return preview
    pending = run.observer_pending
    if pending is not None and pending.execution_id is None:
        reason = "Remote execution identity or proof of non-submission is missing"
    elif pending is not None and pending.purpose == "observe":
        reason = "Retirement of the exact reader and its live file transfer is unproved"
    elif pending is not None and pending.phase == "stat":
        reason = "Remote file download retirement is unproved"
    elif pending is not None:
        reason = "Exact terminal command exit is unproved"
    elif run.result_id is None:
        reason = "Original result receipt is unavailable"
    elif run.lost_resource:
        reason = "Provider loss is recorded"
    elif run.delete_requested:
        reason = (
            "Awaiting confirmed absence of the exact resource"
            if run.delete_acknowledged
            else "Resource deletion outcome needs reconciliation"
        )
    else:
        reason = run.reason or "Release requires fresh proof of custody and resource identity"
    preview["runtime_resource"] = {"state": "held", "reason": reason}
    return preview


def live_status(root: Path, run: Run, *, timeout: float = 10) -> dict[str, object]:
    began = time.monotonic()
    checked_at = time.time()
    live: dict[str, object] = {
        "checked_at": _utc(checked_at),
        "source": "opensandbox"
        if run.target
        else "docker"
        if run.mode == "container"
        else run.mode,
        "resource_state": "not_created",
        "provider_state": None,
        "probe": "not_checked",
        "probe_layer": "registry",
        "receiver": "unstarted",
        "exit_code": None,
        "oom_killed": None,
        "last_event": None,
        "last_progress_at": None,
    }
    if run.finished_at is not None:
        if run.cleanup_requested and not run.lost_resource:
            live["resource_state"] = "removed"
    elif run.resource_id is not None:
        live.update(resource_state="unknown", receiver="unknown")
        replies: Queue[dict[str, object]] = Queue()
        with probe_deadline(began + timeout):
            context = copy_context()
        Thread(target=context.run, args=(_measure, root, run, replies), daemon=True).start()
        while True:
            try:
                note = replies.get(timeout=max(0, timeout - (time.monotonic() - began)))
            except Empty:
                live["probe"] = "timeout"
                if live["probe_layer"] == "registry":
                    live["probe_layer"] = "provider"
                break
            if not note:
                break
            live.update(note)
    elif run.create_intent:
        live["resource_state"] = "unknown"
    current = Registry(root).get(run.id)
    if (run.resource_id, run.stage, run.finished_at, run.cleanup_requested) != (
        current.resource_id,
        current.stage,
        current.finished_at,
        current.cleanup_requested,
    ):
        live.update(
            probe="stale",
            probe_layer="registry",
            resource_state="unknown",
            provider_state=None,
            receiver="unknown",
            exit_code=None,
            oom_killed=None,
            last_event=None,
            last_progress_at=None,
        )
        live.pop("active_commands", None)
        live.pop("routes", None)
    elif current.mode == "container" and current.result is None and current.routes:
        # Only Control's owned observation stream may supply remote Runtime evidence.
        live["routes"] = list(current.routes)
    if live["last_event"] is None:
        for event, when in (
            ("owner_question", current.question_at),
            ("first_worker", current.first_worker_at),
            ("runtime_started", current.started_at),
            ("prepared", current.prepared_at),
        ):
            if when is not None:
                live.update(
                    last_event=event, last_progress_at=_utc(when), progress_source="registry"
                )
                break
    else:
        live["progress_source"] = "observer"
    assessment, reason, recommendation = _assessment(current, live, checked_at)
    live.update(
        assessment=assessment,
        reason=reason,
        recommendation=recommendation,
        release=_release_preview(current),
    )
    return {**current.public(detail=True), "live": live}


def host_report(
    root: Path, target: HostTarget, *, draining: bool | None = None
) -> dict[str, object]:
    registry = Registry(root)
    before = registry.server_state(target, draining=draining)
    remaining = _reserves(registry, target)
    checked = False
    orphans = []
    project = registry.project_id(create=draining is not None)
    if project is not None:
        try:
            adapter = sandbox_adapter(target, project, connection_material(root, target))
            resources = adapter.list_project()
            active = {
                run.id
                for run in registry.list(open_only=True)
                if run.target is not None and run.target.server == target.server
            }
            orphans = [
                {
                    "host": target.name,
                    "resource_id": resource.id,
                    "run_id": resource.run_id,
                    "reason": "no_active_run",
                }
                for resource in resources
                if resource.run_id not in active
            ]
            remaining = _reserves(registry, target)
            checked = before.generation == registry.server_state(target).generation
        except OSError, ValueError:
            resources = ()
    else:
        resources = ()
    return {
        "host": target.name,
        "draining": registry.server_state(target).draining,
        "reserved_runs": remaining,
        "checked_at": _utc(time.time()),
        "inventory_complete": checked,
        "orphans": orphans if checked else [],
        "release_confirmed": checked and not resources and remaining == 0,
    }


def _reserves(registry: Registry, target: HostTarget) -> int:
    return sum(
        run.target is not None and run.target.server == target.server and run.reserved
        for run in registry.list(open_only=True)
    )


def recover_run(
    root: Path,
    registry: Registry,
    run: Run,
    *,
    verify_unstarted: str | None = None,
    dispatch_id: str | None = None,
    automatic: bool = False,
) -> Run:
    require(bool(verify_unstarted) == bool(dispatch_id), "Need node and dispatch together")
    if run.reader_recovery is not None:
        require(
            not automatic
            and verify_unstarted is None
            and dispatch_id is None
            and run.reader_recovery_matches(requested=False),
            "Reader recovery requires the exact exhausted observation hold",
        )
    require(run.reason != UNPROVED_RETIREMENT, "Previous observation retirement is unproved")
    if run.operation == "preparation" and not run.stop_reason:
        setup = run.metrics.get("worktree_setup")
        if isinstance(setup, dict) and setup.get("state") in {"pending", "failed"}:
            require(verify_unstarted is None, "Worktree setup has no worker dispatch")
            require(
                setup.get("state") == "failed",
                "Worktree setup outcome is unknown; reconcile the original operation first",
            )
            return registry.apply(
                run,
                lambda current: current.model_copy(
                    update={
                        "metrics": {
                            k: v for k, v in current.metrics.items() if k != "worktree_setup"
                        },
                        "wait_reason": None,
                        "reason": None,
                        "diagnostic": None,
                    }
                ),
            )
    if (
        run.intake is not None
        and run.result is None
        and (run.target is None or run.start_confirmed)
    ):
        unstarted = None
        if verify_unstarted is not None and dispatch_id is not None:
            unstarted = (verify_unstarted, dispatch_id)
        return _recover_frozen_runtime(root, registry, run, unstarted, automatic=automatic)
    if (
        run.pilot_bundle_sha256 is not None
        and run.mode == "worktree"
        and run.result is None
        and run.finished_at is None
    ):
        environment = Environment(root, run)
        resource = environment.reconcile()
        require(resource is not None, "Pilot worktree is unavailable")
        assert resource is not None
        from factory.environment import settings, use_environment
        from factory.isolated_runs.binding import CONTROL, read_binding
        from factory.isolated_runs.receiver_lifecycle import reconcile_stopped_unbound_creates
        from factory.runtime.implement_runtime import (
            _reconcile_pilot_attempt,
            reconcile_pilot_unstarted,
        )
        from factory.runtime.workflow import Ledger

        require(isinstance(resource, Path), "Pilot requires a managed worktree")
        assert isinstance(resource, Path)
        ledger = Ledger(resource)
        binding = read_binding(environment.directory)
        require(
            binding.run_id == run.id
            and binding.pilot_bundle_sha256 == run.pilot_bundle_sha256
            and Path(binding.workspace) == resource,
            "Pilot host and Runtime bindings differ",
        )
        stop_marker = environment.directory / "stop.json"
        stopped = stop_marker.is_file()
        require(not run.stop_reason or stopped, "Pilot stop has not reached the Runtime")
        process = None if stopped else environment.observe(resource).process
        require(process != "unknown", "Pilot Runtime identity is unknown")
        with use_environment({**settings(), CONTROL: str(environment.directory)}):
            if verify_unstarted is not None:
                assert dispatch_id is not None
                proved = reconcile_pilot_unstarted(ledger, verify_unstarted, dispatch_id)
                require(proved, "Journal cannot prove the worker was not created")
            else:
                if stopped and binding.worker_scope is not None:
                    reconcile_stopped_unbound_creates(environment.directory, binding)
                observer = environment.cessation_observer(stop=stopped)
                reconcilable = {"unknown", "done", "blocked"} if stopped else {"unknown"}
                for node_id, attempt in ledger.read()["nodes"].items():
                    if attempt["status"] in reconcilable and "dispatch_id" in attempt:
                        _reconcile_pilot_attempt(ledger, node_id, observer)
        if process in {"unstarted", "exited"} and not stop_marker.is_file():
            environment.call(resource, "start", detach=True)
        return run
    require(verify_unstarted is None, "Unstarted verification requires an active managed Runtime")
    if run.target is None or run.finished_at is not None:
        return run
    environment = Environment(root, run)
    adapter = environment.sandbox
    if adapter is None:
        return run
    adapter.probe()
    if run.resource_id is not None or run.create_intent is not None:
        environment.reconcile()
        if run.recovery_hold and run.resource_id is not None:
            return registry.apply(
                run,
                lambda current: current.model_copy(
                    update={"recovery_seen": (), "recovery_hold": None, "reason": None},
                ),
            )
        return run
    require(not adapter.find(run.id), "Sandbox ownership needs reconciliation before recovery")
    if run.operation == "queue" and run.admission_blocked:
        return registry.apply(
            run,
            lambda current: current.model_copy(
                update={
                    "admission_blocked": False,
                    "create_count": 0,
                    "reason": "Awaiting admission",
                },
            ),
        )
    return run


def _recover_frozen_runtime(
    root: Path,
    registry: Registry,
    run: Run,
    unstarted: tuple[str, str] | None,
    *,
    automatic: bool,
) -> Run:
    from factory.isolated_runs.binding import read_binding
    from factory.isolated_runs.receiver_records import RecoveryReceipt

    require(
        run.reserved and run.prepared_at is not None and not run.stop_reason,
        "Recovery requires an active prepared Runtime",
    )
    environment = Environment(root, run)
    resource = environment.reconcile()
    require(
        isinstance(resource, Path)
        or (
            run.start_confirmed
            and (
                isinstance(resource, Container)
                and resource.running
                or isinstance(resource, SandboxResource)
                and resource.status == "running"
            )
        ),
        "Runtime environment does not match the confirmed resource",
    )
    assert isinstance(resource, Path | Container | SandboxResource)
    candidate = environment.binding(
        str(resource) if isinstance(resource, Path) else WORKSPACE,
        resource_id=resource.id if not isinstance(resource, Path) else None,
    )
    scope = candidate.worker_scope
    require(
        scope is not None
        and (
            isinstance(resource, SandboxResource)
            or candidate == read_binding(environment.directory)
        ),
        "Recovery binding differs from the current Runtime",
    )
    assert scope is not None
    if (recovery := run.reader_recovery) is not None:
        source = recovery.source
        require(
            source == environment.fact_source(resource)
            and (scope.address, scope.resource_id, scope.start_attempt_id)
            == (source.address, source.resource_id, source.start_attempt_id),
            "Reader recovery belongs to another Runtime",
        )

        def request_reader(current: Run) -> Run:
            require(current == run, "Reader recovery changed during verification")
            wait, reason = recovery.retained_wait or (None, None)
            return current.model_copy(
                update={
                    "reader_recovery": recovery.model_copy(update={"requested": True}),
                    "reason": reason,
                    "wait_reason": wait,
                }
            )

        if run.recovery_hold is None:
            return registry.apply(run, request_reader)
    details = ("automatic",) if automatic else unstarted or ()
    local_worktree_recovery = (
        not automatic
        and unstarted is None
        and candidate.mode == "worktree"
        and candidate.local_generation is not None
        and candidate.native_local
    )

    def checkpoint() -> None:
        current = registry.apply(
            run, lambda current: current, local_worktree_recovery=local_worktree_recovery
        )
        require(
            current.reader_recovery == run.reader_recovery
            and (run.reader_recovery is None or current == run),
            "Reader recovery changed during verification",
        )

    checkpoint()
    observed = RecoveryReceipt.model_validate_json(
        environment.call(
            resource,
            "managed-recover",
            scope.model_dump_json(),
            *details,
            checkpoint=checkpoint,
        )
    )
    require(observed.scope == scope, "Recovery receipt belongs to another Runtime")

    def finish(current: Run) -> Run:
        if (
            current.reader_recovery != run.reader_recovery
            or current.reason != run.reason
            or current.wait_reason != run.wait_reason
            or current.recovery_hold != run.recovery_hold
        ):
            return current
        if current.reader_recovery is not None:
            # The writer receipt settles only the journal hold. Reading needs its own request.
            return current.model_copy(
                update={
                    "recovery_seen": (),
                    "recovery_hold": None,
                    "reason": "observation-interrupted",
                    "reader_recovery": current.reader_recovery.model_copy(
                        update={"retained_wait": None}
                    ),
                }
            )
        return current.model_copy(
            update={"recovery_seen": (), "recovery_hold": None, "reason": None}
        )

    return registry.apply(run, finish, local_worktree_recovery=local_worktree_recovery)
