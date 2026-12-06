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
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.docker import DockerOwnershipError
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
        if resource_state not in {"running", "present"} or run.prepared_at is None:
            return
        layer = "observer"
        replies.put({"probe_layer": layer, "probe": "not_checked"})
        observer = environment.observe(current, live=True)
        replies.put(
            {
                "probe_layer": layer,
                "probe": "ok",
                "receiver": observer.process,
                "coordinator": observer.coordinator_process,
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
        return (
            "finished",
            "registry_terminal",
            "retrieve" if run.result and run.result.accepted_sha else "inspect",
        )
    if live["probe"] in {"denied", "ownership_mismatch", "workspace_unavailable"}:
        return "unknown", str(live["probe"]), "inspect"
    if live["probe"] in {"unreachable", "stale", "timeout"}:
        return "unknown", str(live["probe"]), "recheck"
    if live["resource_state"] == "stopped" or live["coordinator"] == "exited" and run.journal:
        return "interrupted", "coordinator_or_resource_stopped", "inspect"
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
    if live["coordinator"] == "alive" or run.operation == "preparation" and live["probe"] == "ok":
        return "active", "execution", "wait"
    return "unknown", "progress_unconfirmed", "recheck"


def live_status(root: Path, run: Run, *, timeout: float = 10) -> dict[str, object]:
    began = time.monotonic()
    checked_at = time.time()
    live: dict[str, object] = {
        "checked_at": _utc(checked_at),
        "source": "opensandbox"
        if run.target
        else "docker"
        if run.mode == "container"
        else "worktree",
        "resource_state": "not_created",
        "provider_state": None,
        "probe": "not_checked",
        "probe_layer": "registry",
        "receiver": "unstarted",
        "coordinator": "unstarted",
        "exit_code": None,
        "oom_killed": None,
        "last_event": None,
        "last_progress_at": None,
    }
    if run.finished_at is not None:
        if run.cleanup_requested and not run.lost_resource:
            live["resource_state"] = "removed"
    elif run.resource_id is not None:
        live.update(resource_state="unknown", receiver="unknown", coordinator="unknown")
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
            coordinator="unknown",
            exit_code=None,
            oom_killed=None,
            last_event=None,
            last_progress_at=None,
        )
        live.pop("active_commands", None)
        live.pop("routes", None)
    if live["last_event"] is None:
        for event, when in (
            ("owner_question", current.question_at),
            ("first_worker", current.first_worker_at),
            ("coordinator_started", current.started_at),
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
    live.update(assessment=assessment, reason=reason, recommendation=recommendation)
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


def recover_run(root: Path, registry: Registry, run: Run) -> Run:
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
