"""Start, recover and stop the bound receiver."""

import os
import re
import subprocess
import sys
from pathlib import Path

from factory.contracts.admission import (
    WorkerScope,
)
from factory.database.provider import current_database
from factory.environment import use_environment
from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs import (
    receiver_driver,
    receiver_prepare,
    receiver_read,
    receiver_records,
    receiver_reviews,
)
from factory.isolated_runs.binding import (
    Binding,
    read_binding,
)
from factory.isolated_runs.docker import SCRATCH
from factory.isolated_runs.project import (
    run_directory,
)
from factory.isolated_runs.service import (
    detached_receiver_command,
    installed_launch_environment,
    launch_generation,
)
from factory.isolated_runs.worktree import installed_receiver_command
from factory.project.profile_io import bound_project_locations, parse_yaml
from factory.runtime.contracts import (
    State,
    runtime_fingerprint,
)
from factory.runtime.graph_inputs import load_pilot_bundle, pilot_digest
from factory.runtime.implement_runtime import (
    JournalUnstartedObserver,
    _attempt_address,
    cleanup_cancelled_answer_proofs,
)
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.scheduling.dispatch import mark_unknown, reconcile
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import (
    validate_settings,
)
from factory.runtime.workflow_core import (
    atomic_json,
    graph_identity,
    lock,
    relative,
    require,
)


def _capture_process(directory: Path, name: str, pid: int) -> None:
    started = receiver_read.process_started(pid)
    require(started, f"Cannot establish {name} process identity")
    assert started is not None
    atomic_json(
        directory / f"{name}.pid", receiver_records.Process(pid=pid, started=started).model_dump()
    )


def remote_start(
    directory: Path, resource_id: str, start_attempt_id: str
) -> receiver_records.StartReceipt | None:
    """Spawn once. A disconnected command channel cannot end the child session."""
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        scope = binding.worker_scope
        require(
            binding.mode == "container"
            and scope is not None
            and binding_rules.programmatic(binding),
            "Remote Implement requires a scoped Runtime binding",
        )
        assert scope is not None
        require(
            scope.address.run_id == binding.run_id
            and binding.resource_id == resource_id == scope.resource_id,
            "Remote receiver resource binding changed",
        )
        require(
            binding.start_attempt_id == start_attempt_id == scope.start_attempt_id,
            "Remote receiver start attempt changed",
        )
        receipt = receiver_records.StartReceipt(
            run_id=binding.run_id, resource_id=resource_id, start_attempt_id=start_attempt_id
        )
        prior = receiver_read.start_receipt(directory)
        if prior is not None:
            require(prior == receipt, "Remote receiver start receipt changed")
            return prior
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        starting = directory / "start-intent.json"
        launcher = directory / "start-launch.json"
        if starting.is_file():
            require(
                receiver_records.StartReceipt.model_validate_json(starting.read_bytes()) == receipt,
                "Remote receiver has a different start intent",
            )
            if launcher.is_file() and _launcher_alive(
                receiver_records.Process.model_validate_json(launcher.read_bytes())
            ):
                return None
        atomic_json(starting, receipt.model_dump())
        try:
            child = _spawn_receiver(
                directory,
                binding,
                binding_rules.bound_environment(directory, binding),
                remote=True,
                expected_previous="null",
            )
        except OSError:
            starting.unlink()
            raise
        if (started := receiver_read.process_started(child.pid)) is not None:
            atomic_json(
                launcher,
                receiver_records.Process(pid=child.pid, started=started).model_dump(mode="json"),
            )
        return None


def _launcher_alive(process: receiver_records.Process) -> bool:
    started = receiver_read.process_started(process.pid)
    if started is None:
        return False
    require(started == process.started, "Receiver launcher identity changed")
    return True


def _spawn_receiver(
    directory: Path,
    binding: Binding,
    environment: dict[str, str],
    *,
    remote: bool,
    expected_previous: str | None,
) -> subprocess.Popen[bytes]:
    extra = (expected_previous,) if expected_previous is not None else ()
    action = "remote-run" if remote else "start"
    locations = bound_project_locations(binding.workspace)
    if binding.detached_runtime_sha256 is not None:
        require(directory == Path(SCRATCH), "Detached Docker recovery scratch changed")
        argv = detached_receiver_command(
            binding.detached_runtime_sha256,
            "remote-run" if binding.opensandbox else "start",
            *extra,
        )
    elif locations is not None:
        require(
            not remote and binding.local_generation is not None, "Missing installed start binding"
        )
        assert binding.local_generation is not None
        argv = installed_receiver_command(
            locations, binding.local_generation, action, directory, *extra
        )
        environment = installed_launch_environment(Path(binding.workspace))
    else:
        argv = (
            sys.executable,
            "-m",
            "factory.isolated_runs.receiver",
            action,
            str(directory),
            *extra,
        )
    with (directory / "receiver.stderr").open("ab") as errors:
        return subprocess.Popen(
            argv,
            cwd=binding.workspace,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            start_new_session=True,
            umask=0o077 if remote and binding.worker_scope is not None else -1,
        )


def recover_managed_receiver(
    directory: Path,
    scope: WorkerScope,
    *,
    unstarted: tuple[str, str] | None = None,
    automatic: bool = False,
) -> receiver_records.RecoveryReceipt:
    with lock(directory / "receiver.lock", wait=True):
        binding = _managed_recovery_binding(directory, scope)
        _require_local_launch_owner(directory, binding)
        process = receiver_read.process_status(directory, "receiver")
        previous = receiver_read.read_process(directory, "receiver")
        require(previous is not None, "Runtime has no confirmed process identity")
        assert previous is not None
        environment = binding_rules.bound_environment(directory, binding)
        ledger = Ledger(Path(binding.workspace))
        revalidate_owner = (
            not automatic
            and unstarted is None
            and receiver_prepare.parallel_local_worktree(ledger.root, binding)
        )
        if process == "alive" and unstarted is None:
            if revalidate_owner and ledger.runs.has_current(ledger.root):
                require(
                    not (directory / "receiver.exited").is_file(),
                    "Runtime exit is still settling. Retry runs recover after it exits.",
                )
                with use_environment(environment), ledger.locked(wait=True):
                    state = ledger.read()
                    receiver_read.validate_pilot_journal(state, binding)
                    receiver_driver.revalidate_task_checkouts(directory, ledger, state)
            return receiver_records.RecoveryReceipt(scope=scope, state="alive", previous=previous)
        require(process == "exited", "Runtime exit is unconfirmed")
        with ledger.locked(wait=True):
            state = ledger.read()
            receiver_read.validate_pilot_journal(state, binding)
            require(state["status"] == "active", "Runtime journal is already terminal")
            if unstarted is not None:
                _verify_managed_unstarted(ledger, state, *unstarted)
                state = ledger.read()
        with use_environment(environment):
            _reconcile_interrupted_checks(ledger, state, stopping=False)
        state = ledger.read()
        require(
            not ledger.active_commands(state),
            "Runtime recovery requires confirmed cessation of prior workers and checks",
        )
        bound = receiver_driver.interrupted_bound_nodes(state)
        supervisor = None
        if (binding.opensandbox or bound) and not binding.native_local:
            supervisor = receiver_prepare.bound_pilot_supervisor(directory, binding, environment)

    # The prompt importer independently takes the receiver lock and checks the stop boundary.
    with use_environment(environment):
        if binding.native_local:
            from factory.isolated_runs.macos_worker import recover_interrupted_attempts

            recover_interrupted_attempts(ledger, directory, binding)
            receiver_reviews.recover_local_reviews(ledger, directory, binding)
        if supervisor is not None:
            receiver = receiver_driver.PilotReceiver(
                ledger, directory, binding, supervisor, environment
            )
            for node_id in bound:
                receiver.restore_interrupted_prompt(node_id)

    with lock(directory / "receiver.lock", wait=True), use_environment(environment):
        require(_managed_recovery_binding(directory, scope) == binding, "Recovery binding changed")
        _require_local_launch_owner(directory, binding)
        require(
            receiver_read.read_process(directory, "receiver") == previous
            and receiver_read.process_status(directory, "receiver") == "exited",
            "Original Runtime identity changed during recovery",
        )
        state = ledger.read()
        receiver_read.validate_pilot_journal(state, binding)
        require(state["status"] == "active", "Runtime journal is already terminal")
        receiver_driver.reconcile_interrupted_bound_workers(ledger, binding, stopping=False)
        with ledger.locked(wait=True):
            _verify_managed_recovery(
                ledger, binding, native_reviews=directory if binding.native_local else None
            )
            state = ledger.read()
            if revalidate_owner:
                receiver_driver.revalidate_task_checkouts(directory, ledger, state)
        marker = directory / "recover-intent.json"
        launch_path = directory / "recover-launch.json"
        receipt = receiver_records.RecoveryReceipt(
            scope=scope,
            state="requested",
            previous=previous,
            checkpoint=(
                _local_recovery_checkpoint(ledger.root, state)
                if binding.local_generation is not None
                or binding.detached_runtime_sha256 is not None
                else None
            ),
        )
        if marker.is_file():
            earlier = receiver_records.RecoveryReceipt.model_validate_json(marker.read_bytes())
            require(earlier.scope == scope, "Recovery intent belongs to another Runtime")
            if earlier == receipt and launch_path.is_file():
                launched = receiver_records.RecoveryLaunch.model_validate_json(
                    launch_path.read_bytes()
                )
                if launched.request == receipt and _launcher_alive(launched.process):
                    return earlier
            require(
                not automatic or earlier.checkpoint != receipt.checkpoint,
                "Runtime recovery returned to the same journal checkpoint. Inspect the receiver log.",
            )
        if binding.local_generation is not None:
            root = Path(binding.workspace)
            graph, config = receiver_prepare.installed_candidate(root, binding)
            receiver_prepare.require_installed_runtime_qualification(
                root, binding.mode, graph, config, remote=binding.opensandbox
            )
            _require_local_launch_owner(directory, binding)
        atomic_json(marker, receipt.model_dump(mode="json"))
        try:
            child = _spawn_receiver(
                directory,
                binding,
                environment,
                remote=binding.mode == "container",
                expected_previous=previous.model_dump_json(),
            )
        except OSError:
            marker.unlink()
            raise
        # If delivery was cut before this receipt, the receiver lock still gates
        # each candidate before it records itself and enters Runtime.
        if (started := receiver_read.process_started(child.pid)) is not None:
            verified = receiver_records.RecoveryLaunch(
                request=receipt, process=receiver_records.Process(pid=child.pid, started=started)
            )
            atomic_json(launch_path, verified.model_dump(mode="json"))
        return receipt


def _managed_recovery_binding(directory: Path, scope: WorkerScope) -> Binding:
    binding = read_binding(directory)
    require(
        binding.worker_scope == scope
        and binding.intake is not None
        and binding_rules.programmatic(binding),
        "Recovery belongs to another managed Runtime",
    )
    require(not (directory / "stop.json").exists(), "Run was stopped")
    if binding.mode == "container":
        require(
            receiver_read.start_receipt(directory)
            == receiver_records.StartReceipt(
                run_id=binding.run_id,
                resource_id=scope.resource_id,
                start_attempt_id=scope.start_attempt_id,
            ),
            "Recovery lacks the original container start receipt",
        )
    return binding


def _require_local_launch_owner(directory: Path, binding: Binding) -> None:
    if binding.local_generation is None:
        return
    from factory.database.sqlite.isolated_run_registry import Registry

    locations = bound_project_locations()
    require(locations is not None, "Installed launch needs the bound project")
    assert locations is not None
    root = locations.project.checkout.root.directory
    registry = Registry(root)
    run = registry.get(binding.run_id)
    require(run.reserved and not run.stop_reason, "Run no longer authorizes Runtime launch")
    scope, grant = binding.worker_scope, run.copy_grant
    require(
        locations.run_id == binding.run_id
        and directory == run_directory(root, run.id) / "receiver"
        and scope is not None
        and scope.address.factory_id == registry.project_id()
        and scope.start_attempt_id == run.start_attempt_id
        and scope.resource_id == run.resource_id == binding.workspace
        and grant is not None
        and grant.checkout == locations.workspace
        and grant.token == binding.copy_token
        and run.intake == binding.intake
        and run.terminal_authority == binding.terminal_authority
        and launch_generation(locations.installation) == binding.local_generation,
        "Installed Runtime launch authority changed",
    )
    assert grant is not None
    grant.verify()


def _reconcile_interrupted_checks(ledger: Ledger, state: State, *, stopping: bool) -> None:
    for execution, receipt in ledger.active_commands(state).items():
        ledger.reconcile_check(execution, abandon_unstarted=stopping and "owner" not in receipt)


def _verify_managed_unstarted(ledger: Ledger, state: State, node_id: str, dispatch_id: str) -> None:
    attempt = state["nodes"].get(node_id)
    require(
        attempt is not None and attempt.get("dispatch_id") == dispatch_id,
        "Recovery names another worker attempt",
    )
    if dispatch_id not in receiver_read.pilot_settled_workers(state):
        require(
            _settle_unstarted_worker(ledger, state, node_id, JournalUnstartedObserver(ledger)),
            "Journal cannot prove the worker was not created",
        )


def _verify_managed_recovery(
    ledger: Ledger, binding: Binding, *, native_reviews: Path | None = None
) -> None:
    state = ledger.read()
    receiver_read.validate_pilot_journal(state, binding)
    require(state["status"] == "active", "Runtime journal is already terminal")
    require(
        not receiver_driver.pilot_stop_pending(state)
        and not ledger.active_commands(state)
        and not receiver_reviews.managed_review_pending(
            ledger.root, state, native_recovery=native_reviews
        ),
        "Runtime recovery requires confirmed cessation of prior workers and checks",
    )


def _local_recovery_checkpoint(root: Path, state: State) -> str:
    reviews = current_database().processes
    children = [
        [key, reviews.get(root, key).revision]
        for key in sorted(receiver_read.managed_review_ids(state))
    ]
    return graph_identity([state["revision"], len(state["events"]), children])


def start(directory: Path, *, remote: bool = False, expected_previous: str | None = None) -> None:
    binding = read_binding(directory)
    detached = binding.detached_runtime_sha256 is not None
    require(not binding.opensandbox or remote, "OpenSandbox needs the scoped remote start route")
    require(binding_rules.programmatic(binding), "Implement Runtime requires a qualified graph")
    root = Path(binding.workspace)
    graph: object | None = None
    if binding.intake is None:
        config = validate_settings(parse_yaml((root / binding.config_path).read_text()))
        trusted = pilot_digest(binding.task, config.get("implement", {}).get("pilot_bundle_sha256"))
        require(trusted == binding.pilot_bundle_sha256, "Pilot configuration changed")
        assert trusted is not None
        graph = load_pilot_bundle(root, binding.task, trusted)
    with lock(directory / "receiver.lock", wait=True):
        if (directory / "stop.json").exists():
            return
        require(read_binding(directory) == binding, "Runtime launch binding changed")
        _require_local_launch_owner(directory, binding)
        if expected_previous is not None:
            previous = (
                None
                if expected_previous == "null"
                else receiver_records.Process.model_validate_json(expected_previous)
            )
            if receiver_read.read_process(directory, "receiver") != previous:
                return
        process = receiver_read.process_status(directory, "receiver")
        if process in {"alive", "unknown"}:
            return
        if process == "exited":
            (directory / "receiver.exited").unlink(missing_ok=True)
        if remote:
            require(binding.worker_scope is not None, "Remote Implement requires a scoped Runtime")
            receipt = receiver_records.StartReceipt.model_validate_json(
                (directory / "start-intent.json").read_bytes()
            )
            require(
                (receipt.run_id, receipt.resource_id, receipt.start_attempt_id)
                == (binding.run_id, binding.resource_id, binding.start_attempt_id),
                "Remote receiver start intent differs from its binding",
            )
        elif detached:
            scope = binding.worker_scope
            assert scope is not None
            receipt = receiver_records.StartReceipt(
                run_id=binding.run_id,
                resource_id=scope.resource_id,
                start_attempt_id=scope.start_attempt_id,
            )
            require(
                receiver_records.StartReceipt.model_validate_json(
                    relative(directory, "start-intent.json").read_bytes()
                )
                == receipt,
                "Docker receiver start intent differs from its binding",
            )
            saved = receiver_read.start_receipt(directory)
            require(
                saved in (None, receipt), "Docker receiver start receipt differs from its binding"
            )
        _capture_process(directory, "receiver", os.getpid())
        if detached:
            try:
                receiver_prepare.start_docker_supervisor(directory, binding)
            except (OSError, ValueError) as exc:
                atomic_json(directory / "receiver.exited", {"error": str(exc)})
                raise
        if remote or detached:
            atomic_json(directory / "start-receipt.json", receipt.model_dump())
    try:
        receiver_driver.start_pilot(directory, binding, graph)
    except (OSError, ValueError) as exc:
        atomic_json(directory / "receiver.exited", {"error": str(exc)})
        raise


def reconcile_stopped_unbound_creates(directory: Path, binding: Binding) -> None:
    with lock(directory / "receiver.lock", wait=True):
        require(read_binding(directory) == binding, "Stop binding changed")
        _reconcile_stopped_unbound_creates(directory, binding)


def _reconcile_stopped_unbound_creates(directory: Path, binding: Binding) -> None:
    """Called with the receiver lock held after an owner stop."""
    if binding.worker_scope is None or not (directory / "stop.json").is_file():
        return
    require(binding_rules.programmatic(binding), "Invalid Runtime stop binding")
    ledger = Ledger(Path(binding.workspace))
    from factory.runtime.implement_runtime import default_cessation_observer

    observer = default_cessation_observer(stop=True)
    unstarted = JournalUnstartedObserver(ledger)
    with ledger.locked(wait=True):
        state = ledger.read()
        require(
            state["run_id"] == binding.run_id
            and runtime_fingerprint(state) == binding.runtime_sha256,
            "Pilot journal does not match the bound graph",
        )
        if state["status"] != "active":
            return
        for node in state["graph"]["nodes"]:
            attempt = state["nodes"][node["id"]]
            if attempt["status"] != "unknown":
                continue
            address = receiver_read.unbound_create_address(state, node["id"])
            if address is None:
                if attempt.get("dispatch_id"):
                    _settle_unstarted_worker(ledger, state, node["id"], unstarted)
                continue
            if address.handle is None:
                continue
            observation = observer.observe(address)
            if (
                observation is None
                or observation.address != address
                or observation.kind not in {"effects_stopped", "not_created"}
                or not re.fullmatch(r"[0-9a-f]{64}", observation.proof_id)
            ):
                continue
            if node["stage"] in {"work", "docs"} and not binding.native_local:
                receiver_driver.revoke_pilot_writer_scope(ledger.root, node.get("owns", []))
            release = getattr(observer, "release", None)
            if not callable(release) or not release(address):
                continue
            reconcile(attempt, "blocked", observation.proof_id)
            ledger.save(
                state,
                "pilot_worker_stopped",
                node=address.node_id,
                dispatch_id=address.dispatch_id,
                operation_key=address.operation_key,
                generation=address.generation,
                session=address.handle,
                status=observation.kind,
                evidence=observation.proof_id,
            )


def _settle_unstarted_worker(
    ledger: Ledger, state: State, node_id: str, observer: JournalUnstartedObserver
) -> bool:
    address = _attempt_address(ledger, node_id)
    receipt = observer.observe(address)
    if receipt is None:
        return False
    attempt = state["nodes"][node_id]
    if attempt["status"] == "reserved":
        reason = "Previous Runtime exited before creating the worker"
        mark_unknown(attempt, reason)
        ledger.save(state, "unknown", node=node_id, reason=reason)
    reconcile(attempt, "blocked", receipt.proof_id)
    ledger.save(
        state,
        "pilot_worker_stopped",
        node=node_id,
        dispatch_id=address.dispatch_id,
        operation_key=address.operation_key,
        generation=address.generation,
        status="not_created",
        evidence=receipt.proof_id,
    )
    return True


def _stop_pilot_workers(
    directory: Path, binding: Binding, ledger: Ledger, state: State, reason: str
) -> State:
    if not receiver_driver.pilot_stop_pending(state):
        return state
    for node, attempt in state["nodes"].items():
        if (
            attempt["status"] in {"running", "unknown"}
            and attempt.get("handle")
            and state["config"]["profiles"][attempt["profile"]]["runner"] == "pydantic"
        ):
            from factory.isolated_runs.pydantic_worker.evidence import hold_interrupted

            hold_interrupted(ledger, directory, node, attempt["dispatch_id"], reason)
        elif attempt["status"] in {"reserved", "running"}:
            ledger.unknown(node, reason, expected_dispatch=attempt.get("dispatch_id"))
    _reconcile_stopped_unbound_creates(directory, binding)
    if (
        binding.worker_scope is not None
        and receiver_read.process_status(directory, "receiver") == "exited"
        and receiver_driver.interrupted_bound_nodes(ledger.read())
    ):
        if not binding.opensandbox and not binding.native_local:
            receiver_prepare.bound_pilot_supervisor(
                directory, binding, binding_rules.bound_environment(directory, binding)
            )
        receiver_driver.reconcile_interrupted_bound_workers(ledger, binding, stopping=True)
    return ledger.read()


def stop(
    directory: Path,
    reason: str,
    *,
    scope: WorkerScope | None = None,
) -> receiver_records.ObservationView:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    pilot = binding_rules.programmatic(binding)
    with (
        lock(directory / "receiver.lock", wait=True),
        use_environment(binding_rules.bound_environment(directory, binding)),
    ):
        require(binding.worker_scope == scope, "Stop belongs to another Runtime binding")
        require(read_binding(directory) == binding, "Stop binding changed")
        state = receiver_read.journal(root, binding)
        if pilot and state is not None:
            if scope is not None:
                receiver_read.require_sandbox_start(directory, binding, scope)
            require(
                runtime_fingerprint(state) == binding.runtime_sha256,
                "Pilot journal does not match the bound graph",
            )
        if state is not None and receiver_read.result_from_state(state) is not None:
            require(
                not pilot or not receiver_driver.pilot_stop_pending(state),
                "Pilot writer cessation is unproved",
            )
            if state["status"] == "cancelled":
                cleanup_cancelled_answer_proofs(state)
            return receiver_read.observe_view(directory)
        if not (directory / "stop.json").is_file():
            atomic_json(directory / "stop.json", {"reason": reason})
        if state is not None:
            ledger = Ledger(root)
            if binding.opensandbox and (
                receiver_driver.pilot_stop_pending(state)
                or receiver_reviews.managed_review_pending(root, state)
            ):
                receiver_prepare.sandbox_supervisor(directory, binding)
            if scope is not None and not receiver_reviews.settle_owned_reviews(
                root, state, reason, native_local=binding.native_local
            ):
                return receiver_read.observe_view(directory)
            _reconcile_interrupted_checks(ledger, state, stopping=True)
            state = ledger.read()
            if ledger.active_commands(state):
                return receiver_read.observe_view(directory)
            if pilot:
                if binding.native_local:
                    from factory.isolated_runs.macos_worker import rollback_stopped_publications

                    rollback_stopped_publications(ledger, directory, binding)
                    state = ledger.read()
                state = _stop_pilot_workers(directory, binding, ledger, state, reason)
                if receiver_driver.pilot_stop_pending(state):
                    return receiver_read.observe_view(directory)
            for node, attempt in state["nodes"].items():
                if attempt["status"] in {"reserved", "running"}:
                    ledger.unknown(node, reason, expected_dispatch=attempt.get("dispatch_id"))
                if attempt["status"] in {"reserved", "running", "unknown"}:
                    ledger.resolve(
                        node,
                        "blocked",
                        "Implement worker cessation verified",
                        expected_dispatch=attempt.get("dispatch_id"),
                    )
            lifecycle_graph.archive(ledger, "cancelled", reason, None)
    return receiver_read.observe_view(directory)
