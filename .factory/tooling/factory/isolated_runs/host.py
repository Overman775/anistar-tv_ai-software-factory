"""Drive the pinned host graph independently of the submitting client."""

import subprocess
import time
import uuid
from collections.abc import Callable, Collection
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from factory.database.sqlite.isolated_run_registry import Registry, StaleCheckpoint
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import Answer, Result, Run, WaitReason, WaitSpan
from factory.isolated_runs.docker import SCRATCH, Container
from factory.isolated_runs.environment import Environment, Resource, SandboxLost, sandbox_adapter
from factory.isolated_runs.history import record_docker_exit, seal, verify
from factory.isolated_runs.hosts import ConnectionKey, HostTarget, connection_material
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxAccessError,
    OpenSandboxCommandError,
    OpenSandboxCreateRejected,
    OpenSandboxCreateUnsent,
    OpenSandboxPolicyError,
    OpenSandboxUnavailable,
    SandboxResource,
)
from factory.isolated_runs.project import LAUNCHER, MEMORY, config_location, run_limit
from factory.isolated_runs.publication import publish_result
from factory.isolated_runs.receiver import Observation, StartReceipt
from factory.isolated_runs.run_logs import record_error
from factory.isolated_runs.scheduler import Reachability
from factory.runtime.workflow_config import load_worker_limits
from factory.runtime.workflow_core import Invalid, atomic_json, digest, lock, relative, require

ANSWER_LIMIT = 24 * 60 * 60
TIMEOUT_REASON = "Owner answer deadline expired"


class Host:
    def __init__(self, root: Path):
        self.root = root
        self.registry = Registry(root)
        self._verified_connections: dict[ConnectionKey, str] = {}

    def serve(self) -> None:
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]] = {}
        operations: dict[str, Future[None]] = {}
        with (
            ThreadPoolExecutor(max_workers=8, thread_name_prefix="sandbox-check") as connections,
            ThreadPoolExecutor(max_workers=8, thread_name_prefix="sandbox-run") as executor,
        ):
            self._serve(connections, executor, probes, operations)

    def _serve(
        self,
        connections: ThreadPoolExecutor,
        executor: ThreadPoolExecutor,
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]],
        operations: dict[str, Future[None]],
    ) -> None:
        idle: int = 0
        while idle < 4:
            reachable = self._completed_probes(probes)
            pending = self.registry.admit(lambda config: run_limit(self.root, config), reachable)
            for key, target in pending.items():
                if key not in probes:
                    probes[key] = (target, connections.submit(self.probe, target))
            runs = self.registry.list(open_only=True)
            publications = self.registry.pending_publication()
            idle = 0 if runs or publications else idle + 1
            neighbors = max(0, sum(run.reserved for run in runs) - 1)
            for run_id, current in list(operations.items()):
                if current.done():
                    current.result()
                    del operations[run_id]
            for run in runs:
                if run.reserved and run.target is not None:
                    if run.id not in operations:
                        operations[run.id] = executor.submit(self.tick, run, neighbors)
                elif run.reserved:
                    self.tick(run, neighbors)
            for run in publications:
                delivery = run.request.delivery
                assert delivery is not None
                try:
                    publish_result(self.root, run.id, delivery, automatic=True)
                except (OSError, ValueError) as exc:
                    self.registry.record_publication_failure(run.id, str(exc))
            time.sleep(0.5)

    def probe(self, target: HostTarget) -> tuple[str, Reachability]:
        try:
            material = connection_material(self.root, target)
        except Invalid as exc:
            return "", Reachability(str(exc), manual=True)
        project_id = self.registry.project_id()
        assert project_id is not None
        try:
            sandbox_adapter(target, project_id, material).probe()
            return material.generation, Reachability()
        except OpenSandboxAccessError as exc:
            return material.generation, Reachability(str(exc), manual=True)
        except OSError, ValueError:
            return material.generation, Reachability("Selected sandbox host is not reachable")

    def _completed_probes(
        self,
        probes: dict[ConnectionKey, tuple[HostTarget, Future[tuple[str, Reachability]]]],
    ) -> dict[ConnectionKey, Reachability]:
        results = {}
        for key, (target, future) in list(probes.items()):
            if not future.done():
                continue
            del probes[key]
            generation, result = future.result()
            try:
                current = connection_material(self.root, target).generation
            except Invalid:
                current = ""
            if current == generation:
                results[key] = result
                if result.reason is None:
                    self._verified_connections[key] = generation
                else:
                    self._verified_connections.pop(key, None)
        return results

    def update(self, run: Run, **changes: object) -> Run:
        return self.registry.apply(run, lambda latest: latest.model_copy(update=changes))

    def advance(self, run: Run, outcome: str, **changes: object) -> Run:
        changes.setdefault("wait_reason", "owner" if outcome == "question" else None)
        return self.registry.apply(run, lambda latest: latest.transition(outcome, **changes))

    def tick(self, run: Run, neighbors: int) -> None:
        try:
            if run.operation == "record-outcome":
                self.registry.finalize(run.id)
                return
            if run.target is not None and run.question_at is not None:
                run = self.expire_question(run)
            environment = Environment(self.root, run)
            resource = environment.reconcile()
            if isinstance(resource, SandboxResource) and run.resource_id is None:
                run = self.confirm_resource(run, resource)
            if run.target and run.create_intent and resource is None:
                self.update(run, reason="OpenSandbox create outcome needs reconciliation")
                return
            if run.stop_reason and run.operation in {
                "preparation",
                "startup",
                "observation",
                "owner",
                "reconciliation",
            }:
                run = self.advance(run, "stop", reason=run.stop_reason)
            match run.operation:
                case "preparation":
                    if run.target is not None:
                        self.prepare_sandbox(run, environment, resource)
                    else:
                        self.prepare(run, environment, resource, neighbors)
                case "startup" | "observation" | "owner" | "reconciliation":
                    self.monitor(run, environment, resource, neighbors)
                case "stop":
                    self.stop(run, environment, resource)
                case "archive":
                    self.archive(run, environment, resource)
                case "cleanup":
                    self.cleanup(run, environment, resource)
        except StaleCheckpoint:
            return
        except SandboxLost as exc:
            self.handle_lost(run, str(exc))
        except (OSError, ValueError) as exc:
            latest = self.registry.get(run.id)
            if latest.reserved and not latest.finished_at:
                try:
                    if latest.stage == run.stage and latest.stop_reason == run.stop_reason:
                        if isinstance(exc, OpenSandboxCommandError):
                            details = record_error(self.root, latest, exc)
                            latest = self.update(latest, diagnostic=details)
                        kind: WaitReason = (
                            "connectivity" if isinstance(exc, OpenSandboxUnavailable) else "manual"
                        )
                        self.hold(latest, str(exc), kind=kind)
                except StaleCheckpoint:
                    return

    def expire_question(self, run: Run) -> Run:
        def expire(current: Run) -> Run:
            if current.question_at is None or current.stop_reason or current.result:
                return current
            deadline = current.question_at + ANSWER_LIMIT
            if (
                current.answer is not None
                and current.question is not None
                and current.answer.question == current.question.id
                and current.answer_at is not None
                and current.answer_at < deadline
            ):
                return current
            if time.time() < deadline:
                return current
            return current.model_copy(update={"stop_reason": TIMEOUT_REASON})

        return self.registry.apply(run, expire)

    def confirm_resource(self, run: Run, resource: SandboxResource) -> Run:
        require(
            run.create_intent and resource.run_id == run.id and resource.image == run.image,
            "OpenSandbox resource differs from the create intent",
        )
        return self.update(
            run,
            resource_id=resource.id,
            image_id=resource.image_id,
            platform=resource.platform,
            create_intent=None,
        )

    def prepare_sandbox(
        self, run: Run, environment: Environment, resource: Resource | None
    ) -> None:
        if run.preparation_at is None:
            run = self.update(run, preparation_at=time.time())
        if resource is None:
            run, resource = self.create_sandbox(run, environment)
        if resource is None:
            return
        assert isinstance(resource, SandboxResource)
        if resource.expires_at is not None:
            reason = "OpenSandbox requires an expiration for this sandbox"
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )
            return

        try:
            environment.prepare(
                resource,
                record=lambda phase: self.record_preparation(run, phase),
                checkpoint=lambda: self.checkpoint(run),
            )
        except OpenSandboxPolicyError as exc:
            self.update(run, reason=str(exc), wait_reason="manual")
            return
        except OpenSandboxCommandError as exc:
            latest = self.update(run, diagnostic=record_error(self.root, run, exc))
            reason = str(exc)
            self.advance(
                latest, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )
            return
        self.advance(run, "ready", prepared_at=time.time(), reason=None)

    def checkpoint(self, run: Run) -> None:
        self.registry.apply(run, lambda current: current)

    def checkpoint_answer(self, run: Run) -> None:
        def checked(current: Run) -> Run:
            if current.question != run.question or current.answer != run.answer:
                raise StaleCheckpoint("Owner answer changed before delivery")
            return current

        self.registry.apply(run, checked)

    def create_sandbox(
        self, run: Run, environment: Environment
    ) -> tuple[Run, SandboxResource | None]:
        require(
            not run.create_intent and not run.stop_reason, "Unexpected OpenSandbox create retry"
        )
        assert run.target is not None and environment.sandbox is not None
        current = environment.connection_generation
        verified = self._verified_connections.get(run.target.connection)
        if verified != current:
            if verified is not None:
                self.requeue_sandbox(
                    run,
                    "Sandbox credentials changed after the availability check",
                    count=run.create_count,
                    blocked=False,
                )
                return run, None
            # A restarted host has no in-memory reachability witness for a persisted reserve.
            try:
                environment.sandbox.probe()
            except OpenSandboxAccessError as exc:
                self.requeue_sandbox(run, str(exc), count=run.create_count, blocked=True)
                return run, None
            except OpenSandboxUnavailable as exc:
                self.requeue_sandbox(run, str(exc), count=run.create_count, blocked=False)
                return run, None
        limit = run.create_limit
        require(run.create_count < limit, "OpenSandbox create attempts need owner recovery")
        run = self.update(run, create_count=run.create_count + 1, create_intent=uuid.uuid4().hex)
        try:
            resource = environment.create()
        except (OpenSandboxCreateUnsent, OpenSandboxAccessError) as exc:
            self.requeue_sandbox(
                run,
                str(exc),
                count=run.create_count - 1,
                blocked=isinstance(exc, OpenSandboxAccessError),
            )
            return run, None
        except OpenSandboxCreateRejected as exc:
            self.requeue_sandbox(
                run,
                str(exc),
                count=run.create_count,
                blocked=run.create_count >= limit,
                retry=exc.temporary,
            )
            return run, None
        assert isinstance(resource, SandboxResource)
        return self.confirm_resource(run, resource), resource

    def requeue_sandbox(
        self,
        run: Run,
        reason: str,
        *,
        count: int,
        blocked: bool,
        retry: bool = True,
    ) -> None:
        def confirmed_absence(current: Run) -> Run:
            if (
                current.stage != run.stage
                or current.create_intent != run.create_intent
                or current.target != run.target
                or current.resource_id is not None
                or not current.reserved
            ):
                raise StaleCheckpoint("Create rejection belongs to an earlier intent")
            if current.stop_reason:
                return current.transition("stop", create_intent=None, create_count=count)
            if not retry:
                return current.transition(
                    "failed",
                    create_intent=None,
                    create_count=count,
                    reason=reason,
                    result=Result(outcome="failed", reason=reason),
                )
            return current.transition(
                "requeue",
                reserved=False,
                admitted_at=None,
                preparation_at=None,
                create_intent=None,
                create_count=count,
                reason=reason,
                admission_blocked=blocked,
            )

        self.registry.change(run.id, confirmed_absence)

    def handle_lost(self, run: Run, reason: str) -> None:
        outcome = {
            "preparation": "failed",
            "startup": "failed",
            "observation": "terminal",
            "owner": "terminal",
            "reconciliation": "terminal",
            "stop": "settled",
        }.get(run.operation)
        updates = {
            "lost_resource": True,
            "result": Result(outcome="failed", reason=reason),
            "reason": reason,
            "question": None,
        }
        try:
            if outcome is not None:
                self.advance(run, outcome, **updates)
            elif run.operation == "archive":
                self.update(run, **updates)
        except StaleCheckpoint:
            return

    def prepare(
        self, run: Run, environment: Environment, resource: Resource | None, neighbors: int
    ) -> None:
        if run.preparation_at is None:
            run = self.update(run, preparation_at=time.time())
        if resource is None:
            try:
                resource = environment.create()
            except (OSError, ValueError) as exc:
                # A lost create response is reconciled on a later gate.
                if environment.reconcile() is None:
                    self.advance(
                        run,
                        "failed",
                        result=Result(outcome="failed", reason=str(exc)),
                        reason=str(exc),
                    )
                return
        if run.resource_id is None:
            if isinstance(resource, Container):
                metrics = {
                    **run.metrics,
                    "image_present_before": resource.image_present_before,
                    "image_pull_seconds": resource.image_pull_seconds,
                    "create_seconds": resource.create_seconds,
                    "last_preparation_stage": "container-started"
                    if resource.running
                    else "container-created",
                }
                run = self.update(
                    run, resource_id=resource.id, image_id=resource.image_id, metrics=metrics
                )
            else:
                run = self.update(
                    run,
                    resource_id=str(resource),
                    metrics={**run.metrics, "last_preparation_stage": "checkout"},
                )
        try:
            if isinstance(resource, Container) and resource.status == "created":
                assert environment.engine is not None
                resource = environment.engine.start(resource)
                run = self.update(
                    run,
                    metrics={
                        **run.metrics,
                        "start_seconds": resource.start_seconds,
                        "last_preparation_stage": "container-started",
                    },
                )
            run = self.sample(run, environment, resource, neighbors)
            environment.prepare(resource, record=lambda phase: self.record_preparation(run, phase))
        except (OSError, ValueError) as exc:
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=str(exc)), reason=str(exc)
            )
            return
        self.advance(
            run,
            "ready",
            prepared_at=time.time(),
            reason=None,
        )

    def record_preparation(self, run: Run, phase: dict[str, object]) -> None:
        self.registry.apply(
            run,
            lambda latest: latest.model_copy(
                update={
                    "metrics": {
                        **phase,
                        **latest.metrics,
                        "last_preparation_stage": phase["last_preparation_stage"],
                    }
                },
            ),
        )

    def monitor(
        self, run: Run, environment: Environment, resource: Resource | None, neighbors: int
    ) -> None:
        require(resource is not None, "Run environment is unavailable")
        assert resource is not None
        if run.answer is not None:
            self.checkpoint(run)
            self.deliver_answer(run, environment, resource)
        observation = environment.observe(resource)
        run = self.observe_facts(run, observation)
        run = self.sample(run, environment, resource, neighbors)
        self.registry.release_workers(
            run.id, [*observation.settled_workers, *observation.obsolete_workers]
        )
        if (
            observation.process == "alive"
            and not run.stop_reason
            and observation.result is None
            and not observation.unresolved_nodes
            and run.operation != "reconciliation"
        ):
            if isinstance(resource, SandboxResource):
                self.admit_sandbox_workers(run, environment, resource, observation)
            else:
                self.admit_workers(run, environment, obsolete=set(observation.obsolete_workers))
        if run.operation == "startup":
            if isinstance(resource, SandboxResource):
                self.start_sandbox(run, environment, resource, observation)
            else:
                self.start(run, environment, resource, observation)
        elif observation.result is not None:
            self.advance(run, "terminal", result=observation.result, question=None, reason=None)
        elif observation.process != "alive":
            self.hold(run, "Implement coordinator process exited")
        elif observation.question is not None:
            if run.operation == "reconciliation":
                run = self.recovery_progress(run)
                if run.operation == "reconciliation":
                    return
            if run.operation == "observation":
                self.advance(
                    run,
                    "question",
                    question=observation.question,
                    question_at=observation.question.opened_at,
                    reason=None,
                )
            elif observation.question != run.question:
                self.update(
                    run,
                    question=observation.question,
                    question_at=observation.question.opened_at,
                    reason=None,
                )
        elif observation.unresolved_nodes:
            nodes = ", ".join(observation.unresolved_nodes)
            self.hold(run, f"Implement journal needs recovery at: {nodes}")
        elif run.operation in {"owner", "reconciliation"}:
            if run.operation == "owner":
                self.advance(run, "answered", question=None, question_at=None, reason=None)
            else:
                self.recovery_progress(run)

    @staticmethod
    def recovery_receipt(run: Run) -> str | None:
        status = run.journal_status
        if status is None:
            return None
        state = digest(status.model_dump_json().encode())
        return f"{run.stage}:{run.operation}:{state}"

    def recovery_progress(self, run: Run) -> Run:
        receipt = self.recovery_receipt(run.transition("active"))
        if receipt is None:
            return run
        if receipt in run.recovery_seen:
            reason = "Confirmed recovery returned to the same journal checkpoint"
            if (
                run.recovery_hold == receipt
                and run.reason == reason
                and run.wait_reason == "manual"
            ):
                return run
            return self.update(
                run,
                reason=reason,
                recovery_hold=receipt,
                wait_reason="manual",
            )
        return self.advance(
            run,
            "active",
            reason=None,
            recovery_hold=None,
            recovery_seen=(receipt,),
        )

    def start_sandbox(
        self,
        run: Run,
        environment: Environment,
        resource: SandboxResource,
        observation: Observation,
    ) -> None:
        if run.start_attempt_id is None:
            run = self.update(run, start_requested=True, start_attempt_id=uuid.uuid4().hex)
        assert run.start_attempt_id is not None
        expected = StartReceipt(
            run_id=run.id, resource_id=resource.id, start_attempt_id=run.start_attempt_id
        )
        if observation.start_receipt is not None:
            self.confirm_start(run, observation.start_receipt, expected)
        elif observation.process == "unstarted":
            assert environment.sandbox is not None
            environment.sandbox.verify_egress(resource)
            self.checkpoint(run)
            response = environment.call(
                resource,
                "remote-start",
                resource.id,
                run.start_attempt_id,
                checkpoint=lambda: self.checkpoint(run),
            )
            if response.strip() != "null":
                self.confirm_start(run, StartReceipt.model_validate_json(response), expected)
        elif observation.process == "exited":
            self.hold(run, "OpenSandbox start intent needs reconciliation")

    def confirm_start(self, run: Run, actual: StartReceipt, expected: StartReceipt) -> None:
        require(
            (actual.run_id, actual.resource_id) == (expected.run_id, expected.resource_id),
            "OpenSandbox start receipt has a different resource binding",
        )
        if actual != expected:
            self.update(run, reason="OpenSandbox returned a receipt for an earlier startup attempt")
            return
        self.advance(run, "started", start_confirmed=True, started_at=time.time(), reason=None)

    def admit_sandbox_workers(
        self,
        run: Run,
        environment: Environment,
        resource: SandboxResource,
        observation: Observation,
    ) -> None:
        if not run.start_confirmed or run.start_attempt_id is None or run.stop_reason:
            return
        expected = StartReceipt(
            run_id=run.id,
            resource_id=resource.id,
            start_attempt_id=run.start_attempt_id,
        )
        require(
            observation.start_receipt == expected, "Worker report lacks the current start receipt"
        )
        settled = {*observation.obsolete_workers, *observation.settled_workers}
        pending = [
            request for request in observation.worker_requests if request.dispatch not in settled
        ]
        if not pending:
            return
        assert environment.sandbox is not None
        environment.sandbox.verify_egress(resource)
        limits = load_worker_limits(config_location(self.root, run.config_path))
        for lease in pending:
            require(lease.run_id == run.id, "OpenSandbox worker lease identity mismatch")
            if lease.pool in limits and self.registry.worker_lease(lease, limits[lease.pool]):
                # The receiver checks its stop marker, binding and exact request under its lock.
                self.checkpoint(run)
                environment.call(
                    resource,
                    "remote-grant",
                    resource.id,
                    run.start_attempt_id,
                    lease.dispatch,
                    digest(lease.model_dump_json().encode()),
                    checkpoint=lambda: self.checkpoint(run),
                )

    def start(
        self, run: Run, environment: Environment, resource: Resource, observation: Observation
    ) -> None:
        if observation.journal is not None:
            self.advance(run, "started", started_at=time.time(), reason=None)
        elif observation.process == "unstarted":
            self.update(run, start_requested=True)
            environment.call(resource, "start", detach=True)
        elif observation.process == "exited":
            reason = "Implement coordinator exited before journal creation"
            self.advance(
                run, "failed", result=Result(outcome="failed", reason=reason), reason=reason
            )

    def observe_facts(self, run: Run, observation: Observation) -> Run:
        outcomes: dict[str, object] = {
            "journal": observation.journal or run.journal,
            "first_worker_at": run.first_worker_at or observation.first_worker_at,
            "journal_status": observation.journal_status or run.journal_status,
        }
        if observation.journal is not None:
            routes = tuple(
                route.model_dump(mode="json", exclude={"provider_pause_ended"})
                for route in observation.role_routes
            )
            outcomes["routes"] = routes
            provider_waits = dict(run.provider_waits)
            now = time.time()
            receipt = observation.start_receipt
            trusted_attempt = run.target is None or (
                run.start_confirmed
                and receipt is not None
                and (receipt.run_id, receipt.resource_id, receipt.start_attempt_id)
                == (run.id, run.resource_id, run.start_attempt_id)
            )
            for route in observation.role_routes if trusted_attempt else ():
                spans = provider_waits.get(route.dispatch_id, ())
                waiting = bool(spans and spans[-1].ended_at is None)
                if route.provider_pause is not None and not waiting:
                    provider_waits[route.dispatch_id] = (
                        *spans,
                        WaitSpan(reason="provider", began_at=now),
                    )
                elif route.provider_pause_ended and waiting:
                    provider_waits[route.dispatch_id] = (
                        *spans[:-1],
                        spans[-1].model_copy(update={"ended_at": now}),
                    )
            outcomes["provider_waits"] = provider_waits
            if (
                run.wait_reason == "connectivity"
                and observation.process == "alive"
                and not run.recovery_hold
            ):
                outcomes.update(wait_reason=None, reason=None)
            elif run.wait_reason == "provider":
                outcomes["wait_reason"] = None
        return self.update(run, **outcomes)

    def hold(self, run: Run, reason: str, *, kind: WaitReason = "manual") -> None:
        if run.target is not None:
            self.registry.pause_worker_requests(run.id)
        if kind == "connectivity" or run.operation not in {"observation", "owner"}:
            self.update(run, reason=reason, wait_reason=kind)
            return
        receipt = self.recovery_receipt(run)
        self.advance(
            run,
            "reconcile",
            reason=reason,
            wait_reason=kind,
            recovery_seen=(receipt,) if receipt is not None else (),
        )

    def sample(self, run: Run, environment: Environment, resource: Resource, neighbors: int) -> Run:
        if not isinstance(resource, Container):
            return run
        assert environment.engine is not None
        try:
            sample = environment.engine.sample(resource)
        except OSError, ValueError:
            return self.update(
                run,
                metrics={
                    **run.metrics,
                    "missed_observations": int(str(run.metrics.get("missed_observations", 0))) + 1,
                    "last_missed_observation_at": time.time(),
                },
            )
        stats = run.metrics
        memory = sample["memory_mib"]
        prior = stats.get("peak_memory_mib")
        baseline = stats.get("initial_rx_bytes", sample["network_rx_bytes"])
        rx = sample["network_rx_bytes"]
        network = stats.get("preparation_rx_bytes")
        if run.first_worker_at is None and isinstance(baseline, int) and isinstance(rx, int):
            network = max(0, rx - baseline)
        return self.update(
            run,
            metrics={
                **stats,
                **sample,
                "peak_memory_mib": max(prior, memory)
                if isinstance(prior, (float, int)) and memory is not None
                else memory
                if memory is not None
                else prior,
                "initial_rx_bytes": baseline,
                "preparation_rx_bytes": network,
                "maximum_other_slots": max(
                    int(str(stats.get("maximum_other_slots", 0))), neighbors
                ),
            },
        )

    def admit_workers(
        self, run: Run, environment: Environment, *, obsolete: Collection[str] = ()
    ) -> None:
        requests = sorted((environment.directory / "leases").glob("*.request"))
        pending = [
            request
            for request in requests
            if request.stem not in obsolete and not request.with_suffix(".granted").is_file()
        ]
        if not pending:
            return
        limits = load_worker_limits(config_location(self.root, run.config_path))
        for path in pending:
            require(not path.is_symlink(), "Unsafe worker lease request")
            lease = Lease.model_validate_json(path.read_bytes())
            require(
                lease.run_id == run.id and lease.dispatch == path.stem,
                "Worker lease identity mismatch",
            )
            if lease.pool in limits and self.registry.worker_lease(lease, limits[lease.pool]):
                atomic_json(path.with_suffix(".granted"), lease.model_dump(mode="json"))

    def stop(self, run: Run, environment: Environment, resource: Resource | None) -> None:
        reason = run.stop_reason
        assert reason is not None
        if resource is not None and run.prepared_at is not None:
            observed = Observation.model_validate_json(environment.call(resource, "stop", reason))
            run = self.observe_facts(run, observed)
            if observed.result is not None:
                self.advance(run, "settled", result=observed.result, question=None)
                return
            if observed.journal is not None or observed.process in {"alive", "unknown"}:
                return
        self.advance(run, "settled", result=Result(outcome="cancelled", reason=reason))

    def archive(self, run: Run, environment: Environment, resource: Resource | None) -> None:
        if (
            run.journal
            and resource is not None
            and environment.observe(resource).process == "alive"
        ):
            return
        location, checksum = seal(self.root, run, environment, resource)
        if run.target is not None:
            outcome = "lost" if run.lost_resource or resource is None else "opensandbox"
        else:
            outcome = "docker" if isinstance(resource, Container) else "retained"
        self.advance(run, outcome, archive=location, archive_sha256=checksum, reason=None)

    def cleanup(self, run: Run, environment: Environment, resource: Resource | None) -> None:
        verify(self.root, run)
        if not run.cleanup_requested:
            run = self.update(run, cleanup_requested=True)
        if isinstance(resource, Container):
            assert environment.engine is not None
            stopped = environment.engine.stop(resource) if resource.running else resource
            metrics = {
                **run.metrics,
                "exit_code": stopped.exit_code,
                "oom_killed": stopped.oom_killed,
            }
            record_docker_exit(self.root, run, metrics)
            self.update(run, metrics=metrics)
            environment.engine.remove(stopped)
        elif isinstance(resource, SandboxResource):
            assert environment.sandbox is not None
            if run.delete_acknowledged:
                self.update(run, reason="Waiting for confirmed OpenSandbox removal")
                return
            if not run.delete_requested:
                run = self.update(run, delete_requested=True)
            self.checkpoint(run)
            environment.sandbox.remove(resource)
            self.update(
                run, delete_acknowledged=True, reason="Waiting for confirmed OpenSandbox removal"
            )
            return
        self.advance(run, "removed", reason=None)

    def deliver_answer(
        self, run: Run, environment: Environment, resource: Resource | None = None
    ) -> None:
        assert run.answer is not None
        if isinstance(resource, SandboxResource):
            if not run.start_confirmed or run.stop_reason or run.question is None:
                return
            if run.question.id != run.answer.question:
                return
            assert environment.sandbox is not None
            environment.sandbox.write_file(
                resource,
                f"{SCRATCH}/answer.json",
                run.answer.model_dump_json().encode(),
                checkpoint=lambda: self.checkpoint_answer(run),
            )
        else:
            atomic_json(environment.directory / "answer.json", run.answer.model_dump(mode="json"))


def answer(registry: Registry, run_id: str, reply: Answer) -> Run:
    def record(run: Run) -> Run:
        if run.answer is not None and run.answer.question == reply.question:
            require(run.answer == reply, "This question already has another answer")
            return run
        require(
            run.question is not None and run.question.id == reply.question,
            "Question is no longer open for this run",
        )
        require(
            run.operation == "owner" and not run.stop_reason,
            "Run is no longer waiting for the owner",
        )
        assert run.question is not None
        require(
            not reply.authorize_failure or run.question.purpose == "final-failure",
            "Question did not ask to close the run",
        )
        now = time.time()
        if run.target is not None:
            require(
                run.question_at is not None and now < run.question_at + ANSWER_LIMIT,
                "Owner answer deadline expired",
            )
        return run.model_copy(update={"answer": reply, "answer_at": now})

    return registry.change(run_id, record)


def _lock_path(root: Path) -> Path:
    return relative(root, f"{MEMORY}/host.lock")


def _wake_path(root: Path) -> Path:
    return relative(root, f"{MEMORY}/wake.lock")


def serve(root: Path) -> None:
    with ExitStack() as ownership:
        try:
            ownership.enter_context(lock(_lock_path(root)))
        except Invalid as exc:
            if str(exc) != "Ledger locked; retry after the current transaction":
                raise
            return
        host = Host(root)
        while True:
            host.serve()
            with lock(_wake_path(root), wait=True):
                if not (host.registry.list(open_only=True) or host.registry.pending_publication()):
                    ownership.close()
                    return


def wake(root: Path, start: Callable[..., object] = subprocess.Popen) -> None:
    log = relative(root, f"{MEMORY}/host.log")
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(_wake_path(root), wait=True), log.open("ab") as output:
        start(
            [str(root / LAUNCHER), "runs", "serve"],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
