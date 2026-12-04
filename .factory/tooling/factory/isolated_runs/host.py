"""Drive the pinned host graph independently of the submitting client."""

import subprocess
import time
from collections.abc import Callable, Collection
from contextlib import ExitStack
from pathlib import Path

from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.binding import Lease
from factory.isolated_runs.contracts import Answer, Result, Run
from factory.isolated_runs.docker import Container
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.history import record_docker_exit, seal, verify
from factory.isolated_runs.project import LAUNCHER, MEMORY, config_location, run_limit
from factory.isolated_runs.publication import publish_result
from factory.isolated_runs.receiver import Observation
from factory.runtime.workflow_config import load_worker_limits
from factory.runtime.workflow_core import Invalid, atomic_json, lock, relative, require


class Host:
    def __init__(self, root: Path):
        self.root = root
        self.registry = Registry(root)

    def serve(self) -> None:
        idle: int = 0
        while idle < 4:
            self.registry.admit(lambda config: run_limit(self.root, config))
            runs = self.registry.list(open_only=True)
            publications = self.registry.pending_publication()
            idle = 0 if runs or publications else idle + 1
            neighbors = max(0, sum(run.reserved for run in runs) - 1)
            for run in runs:
                if run.reserved:
                    self.tick(run, neighbors)
            for run in publications:
                delivery = run.request.delivery
                assert delivery is not None
                try:
                    publish_result(self.root, run.id, delivery, automatic=True)
                except (OSError, ValueError) as exc:
                    self.registry.record_publication_failure(run.id, str(exc))
            time.sleep(0.5)

    def update(self, run: Run, **changes: object) -> Run:
        return self.registry.change(run.id, lambda latest: latest.model_copy(update=changes))

    def advance(self, run: Run, outcome: str, **changes: object) -> Run:
        return self.registry.change(run.id, lambda latest: latest.transition(outcome, **changes))

    def tick(self, run: Run, neighbors: int) -> None:
        try:
            environment = Environment(self.root, run)
            resource = environment.reconcile()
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
                    self.prepare(run, environment, resource, neighbors)
                case "startup" | "observation" | "owner" | "reconciliation":
                    self.monitor(run, environment, resource, neighbors)
                case "stop":
                    self.stop(run, environment, resource)
                case "archive":
                    self.archive(run, environment, resource)
                case "cleanup":
                    self.cleanup(run, environment, resource)
                case "record-outcome":
                    self.registry.finalize(run.id)
        except (OSError, ValueError) as exc:
            self.hold(run, str(exc))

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
            environment.prepare(
                resource, record=lambda phase: self.record_preparation(run.id, phase)
            )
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

    def record_preparation(self, run_id: str, phase: dict[str, object]) -> None:
        self.registry.change(
            run_id,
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
            self.deliver_answer(run, environment)
        observation = environment.observe(resource)
        run = self.observe_facts(run, observation)
        run = self.sample(run, environment, resource, neighbors)
        self.registry.release_workers(
            run.id, [*observation.settled_workers, *observation.obsolete_workers]
        )
        if observation.process == "alive" and not run.stop_reason and observation.result is None:
            self.admit_workers(run, environment, obsolete=set(observation.obsolete_workers))
        if run.operation == "startup":
            self.start(run, environment, resource, observation)
        elif observation.result is not None:
            self.advance(run, "terminal", result=observation.result, question=None, reason=None)
        elif observation.process != "alive":
            self.hold(run, "Implement coordinator process exited")
        elif observation.question is not None:
            if run.operation == "reconciliation":
                run = self.advance(run, "active", reason=None)
            if run.operation == "observation":
                self.advance(run, "question", question=observation.question, reason=None)
            elif observation.question != run.question:
                self.update(run, question=observation.question, reason=None)
        elif observation.unresolved_nodes:
            nodes = ", ".join(observation.unresolved_nodes)
            self.hold(run, f"Implement journal needs recovery at: {nodes}")
        elif run.operation in {"owner", "reconciliation"}:
            outcome = "answered" if run.operation == "owner" else "active"
            self.advance(run, outcome, question=None, reason=None)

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
        outcomes = {
            "journal": observation.journal or run.journal,
            "first_worker_at": run.first_worker_at or observation.first_worker_at,
            "journal_status": observation.journal_status or run.journal_status,
        }
        return self.update(run, **outcomes)

    def hold(self, run: Run, reason: str) -> None:
        if run.operation in {"observation", "owner"}:
            self.advance(run, "reconcile", reason=reason)
        else:
            self.update(run, reason=reason)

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
        location = seal(self.root, run, environment, resource)
        outcome = "docker" if isinstance(resource, Container) else "retained"
        self.advance(run, outcome, archive=location, reason=None)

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
        self.advance(run, "removed", reason=None)

    @staticmethod
    def deliver_answer(run: Run, environment: Environment) -> None:
        assert run.answer is not None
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
        return run.model_copy(update={"answer": reply})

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
