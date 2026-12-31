"""Drive receiver work and reconcile interrupted worker attempts."""

import os
import stat
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, nullcontext
from contextvars import copy_context
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import IO, Literal

from factory.adapters.acpx_adapter import TransportRunner
from factory.database.sqlite.adapter import (
    storage_directory,
)
from factory.environment import use_environment
from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs import (
    receiver_commands,
    receiver_prepare,
    receiver_read,
    receiver_records,
    receiver_reviews,
)
from factory.isolated_runs.binding import (
    CONTROL,
    Binding,
    binding_config,
    mutation,
    read_answer,
)
from factory.isolated_runs.project import (
    check_shared_checkout,
)
from factory.runtime.contracts import (
    State,
    agent_key,
)
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.implement_runtime import (
    AcpxCessationObserver,
    AttemptAddress,
    CessationObserver,
    PilotPromptAwaitingCessation,
    _attempt_address,
    _pilot_report_ready,
    drive_managed_worktree_graph,
    drive_pilot_attempt,
    pilot_prompt_report_ready,
    prepare_managed_pilot_session,
    question_is_current,
    reconcile_pilot_attempt,
    record_pilot_cessation,
    worker_report_ingress,
)
from factory.runtime.reports.finish_requirements import require_managed_checks
from factory.runtime.scheduling.claim_policy import next_ticket, private_writer
from factory.runtime.scheduling.dispatch import mark_unknown
from factory.runtime.transport.evidence import prompt_request, recorded_prompt_return
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import (
    load_config,
)
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    digest,
    graph_identity,
    lock,
    require,
)
from factory.runtime.workflow_graph import expand_intake_checks


def pilot_stop_pending(state: State) -> bool:
    settled = set(receiver_read.pilot_settled_workers(state))
    return any(
        event["event"] == "reserved" and event.get("dispatch_id") not in settled
        for event in state["events"]
    )


def interrupted_bound_nodes(state: State) -> list[str]:
    settled = receiver_read.pilot_cessation_events(state)
    return [
        node_id
        for node_id, attempt in state["nodes"].items()
        if attempt.get("handle") and attempt["dispatch_id"] not in settled
    ]


def _interrupted_bound_address(ledger: Ledger, state: State, node_id: str) -> AttemptAddress:
    address = _attempt_address(ledger, node_id)
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    operation = "prompt" if state["nodes"][node_id].get("prompt_submitted") else "create"
    require(
        address.handle == f"{address.run_id}-{agent_key(node)}-e{address.generation}"
        and address.operation_key
        == graph_identity([address.run_id, address.dispatch_id, operation])
        and any(
            event["event"] == "bound"
            and event.get("node") == node_id
            and event.get("dispatch_id") == address.dispatch_id
            and event.get("handle") == address.handle
            for event in state["events"]
        )
        and any(
            event["event"] == "transport_requested"
            and event.get("node") == node_id
            and event.get("dispatch_id") == address.dispatch_id
            and event.get("operation") == operation
            and event.get("session") == address.handle
            and event.get("operation_key") == address.operation_key
            for event in state["events"]
        ),
        "Bound worker lacks its original operation identity",
    )
    return address


def _release_managed_worker(
    ledger: Ledger, state: State, address: AttemptAddress, observer: CessationObserver
) -> bool:
    from factory.isolated_runs.macos_worker import MacosCessationObserver

    if address.handle is not None and not isinstance(observer, MacosCessationObserver):
        node = next(item for item in state["graph"]["nodes"] if item["id"] == address.node_id)
        if node["stage"] in {"work", "docs"}:
            revoke_pilot_writer_scope(ledger.root, node.get("owns", []))
    release = getattr(observer, "release", None)
    return bool(release(address)) if callable(release) else False


def reconcile_interrupted_bound_workers(
    ledger: Ledger, binding: Binding, *, stopping: bool
) -> None:
    """Consume the original supervisor's bound cessation proof while the receiver is excluded."""
    with ledger.locked(wait=True):
        state = ledger.read()
        receiver_read.validate_pilot_journal(state, binding)
        for node_id in interrupted_bound_nodes(state):
            address = _interrupted_bound_address(ledger, state, node_id)
            attempt = state["nodes"][node_id]
            # Create/show do not produce a terminal cessation receipt on their own.
            stop_worker = stopping or not attempt.get("prompt_submitted")
            if not stop_worker:
                request = prompt_request(state, address.dispatch_id)
                if request is None or recorded_prompt_return(state, request) is None:
                    if not _pilot_report_ready(state, address, require_ingress=True):
                        continue
                    stop_worker = True
            from factory.runtime.implement_runtime import default_cessation_observer

            observer = default_cessation_observer(stop=stop_worker)
            observation = observer.observe(address)
            if (
                observation is None
                or observation.address != address
                or observation.kind != "effects_stopped"
                or not receiver_records.EXECUTION_ID.fullmatch(observation.proof_id)
                or not _release_managed_worker(ledger, state, address, observer)
            ):
                continue
            if attempt["status"] in {"reserved", "running"}:
                reason = "Original worker effects ceased after Runtime interruption"
                mark_unknown(attempt, reason)
                ledger.save(state, "unknown", node=node_id, reason=reason)
            record_pilot_cessation(ledger, state, observation, stopped=stopping)


def _grant_pilot_writer_scope(
    ledger: Ledger, node_id: str, worker_gid: int, expected_dispatch: str
) -> None:
    """Grant only exact existing pilot outputs before the first dispatch."""
    from factory.project.profile_io import detached_config_project

    with ledger.locked():
        state = ledger.read()
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        attempt = state["nodes"][node_id]
        require(
            attempt["status"] == "reserved" and attempt.get("dispatch_id") == expected_dispatch,
            "Pilot writer reservation changed",
        )
        scope = node.get("owns", [])
        require(bool(scope), "Pilot writer owns no exact files")
        files = (receiver_prepare.pilot_owned_file(ledger.root, name) for name in scope)
        targets = list(files) if detached_config_project(ledger.root) is not None else files
        for path, info in targets:
            os.chown(path, -1, worker_gid)
            os.chmod(path, (stat.S_IMODE(info.st_mode) & 0o700) | 0o060)


def _freeze_pilot_writer_scope(ledger: Ledger, node_id: str) -> None:
    """Remove worker write access to the exact existing pilot output files."""
    with ledger.locked():
        state = ledger.read()
        node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
        require(
            state["nodes"][node_id]["status"] in {"done", "blocked"},
            "Pilot writer is not finished",
        )
        revoke_pilot_writer_scope(ledger.root, node.get("owns", []))


def revoke_pilot_writer_scope(root: Path, scope: list[str]) -> None:
    from factory.project.profile_io import detached_config_project

    require(bool(scope), "Pilot writer owns no exact files")
    files = (receiver_prepare.pilot_owned_file(root, name) for name in scope)
    targets = list(files) if detached_config_project(root) is not None else files
    for path, info in targets:
        os.chmod(path, stat.S_IMODE(info.st_mode) & ~0o022)


def _pilot_transport_step(
    root: Path, argv: list[str], session: str, *, connection: str, effort: object
) -> tuple[str, str | None]:
    from factory.isolated_runs.linux_supervisor import supervised_effort_option

    try:
        tail = argv[argv.index(connection) + 1 :]
    except ValueError as exc:
        raise ValueError("Pilot requires the pinned ACPX connection") from exc
    prompt: str | None = None
    effort_option = supervised_effort_option(connection)
    if tail == ["sessions", "new", "--name", session]:
        step = "create"
    elif tail == ["sessions", "show", session]:
        step = "show"
    elif len(tail) == 5 and tail[:2] == ["set", effort_option] and tail[3:] == ["-s", session]:
        require(tail[2] == effort, "Pilot effort differs")
        step = "set-effort"
    elif len(tail) == 5 and tail[:3] == ["prompt", "-s", session] and tail[3] == "--file":
        step = "prompt"
        packet = Path(tail[4])
        require(
            packet.is_absolute()
            and not packet.is_symlink()
            and packet.resolve().is_relative_to(storage_directory(root, ".factory/memory")),
            "Pilot packet is outside its protected memory",
        )
        prompt = packet.read_text(encoding="utf-8")
    else:
        raise ValueError("Unsupported Linux pilot ACPX operation")
    return step, prompt


@dataclass(frozen=True)
class PilotReceiver:
    ledger: Ledger
    directory: Path
    binding: Binding
    supervisor: tuple[Path, int, dict[str, object]] | None
    environment: dict[str, str]

    def await_supervisor_result(self, address: AttemptAddress, step: str) -> object:
        ledger, directory, supervisor = self.ledger, self.directory, self.supervisor
        from factory.isolated_runs.linux_supervisor import supervisor_request
        from factory.isolated_runs.local_attempt import await_attempt

        assert supervisor is not None
        path, uid, _ = supervisor

        def observe(current: AttemptAddress, stop_sent: bool) -> object | None:
            if step == "prompt" and not stop_sent and pilot_prompt_report_ready(ledger, current):
                raise PilotPromptAwaitingCessation
            observed = supervisor_request(
                path, uid, {"action": "result", "attempt": asdict(current), "step": step}
            )
            require(isinstance(observed, dict), "Pilot result is invalid")
            assert isinstance(observed, dict)
            if observed.get("state") == "returned":
                require(observed.get("value") is not None, "Pilot result is invalid")
                return observed.get("value")
            require(observed.get("state") == "pending", "Pilot result is unknown")
            return None

        def request_stop(current: AttemptAddress) -> None:
            supervisor_request(path, uid, {"action": "stop", "attempt": asdict(current)})

        return await_attempt(
            address,
            observe=observe,
            stopped=(directory / "stop.json").exists,
            request_stop=request_stop,
            interval=0.5,
        )

    def restore_supervisor_prompt(self, address: AttemptAddress, response: object) -> None:
        ledger, supervisor = self.ledger, self.supervisor
        from factory.adapters.acpx_adapter import reconcile_pilot_prompt
        from factory.isolated_runs.linux_supervisor import supervisor_request

        assert supervisor is not None
        require(
            isinstance(response, dict)
            and response.get("tool_enabled", False) == supervisor[2]["factory_tool_enabled"],
            "Recovered pilot tool binding differs from the protected supervisor",
        )
        request = prompt_request(ledger.read(), address.dispatch_id)
        effort_response = None
        if request is not None and request.get("effort_argv"):
            path, uid, _ = supervisor
            observed = supervisor_request(
                path, uid, {"action": "result", "attempt": asdict(address), "step": "set-effort"}
            )
            require(
                isinstance(observed, dict) and observed.get("state") == "returned",
                "Original supervisor effort outcome is unconfirmed",
            )
            assert isinstance(observed, dict)
            effort_response = observed.get("value")
        reconcile_pilot_prompt(ledger, address.node_id, response, effort_response=effort_response)

    def restore_interrupted_prompt(self, node_id: str) -> None:
        from factory.isolated_runs.linux_supervisor import supervisor_request

        ledger = self.ledger
        state = ledger.read()
        if node_id not in interrupted_bound_nodes(state):
            return
        address = _interrupted_bound_address(ledger, state, node_id)
        request = prompt_request(state, address.dispatch_id)
        if request is None or recorded_prompt_return(state, request) is not None:
            return
        assert self.supervisor is not None
        path, uid, _ = self.supervisor
        try:
            observed = supervisor_request(
                path, uid, {"action": "result", "attempt": asdict(address), "step": "prompt"}
            )
            if isinstance(observed, dict) and observed.get("state") == "returned":
                self.restore_supervisor_prompt(address, observed.get("value"))
        except OSError, ValueError, KeyError:
            # Without a durable return or verified ingress, the recovery gate holds the attempt.
            return

    def transport(
        self,
        node_id: str,
        argv: list[str],
        *,
        cwd: Path,
        stdout: IO[str],
        stderr: IO[str],
        check: Literal[False],
    ) -> subprocess.CompletedProcess[str]:
        ledger, directory, supervisor = self.ledger, self.directory, self.supervisor
        dispatch_id = ledger.read()["nodes"][node_id]["dispatch_id"]
        if supervisor is not None:
            from factory.adapters.acpx_adapter import assignment, supervisor_prompt
            from factory.isolated_runs.linux_supervisor import supervisor_request
            from factory.isolated_runs.local_attempt import run_attempt

            state = ledger.read()
            _, profile, _, session = assignment(state, node_id)
            path, uid, info = supervisor
            model = state["config"]["models"][profile["model"]]
            require(
                profile["connection"] == info["connection"]
                and model.get("id") == info["model"]
                and model.get("effort") == info["effort"],
                "Pilot profile differs from the qualified supervisor",
            )
            address = replace(_attempt_address(ledger, node_id), handle=session)
            step, prompt = _pilot_transport_step(
                ledger.root,
                argv,
                session,
                connection=str(info["connection"]),
                effort=info["effort"],
            )
            if step == "prompt" and "packet_receipt" in state["nodes"][node_id]:
                require(
                    info["factory_tool_enabled"] is True and prompt is not None,
                    "Protected packet requires the qualified ACP factory tool",
                )
                assert prompt is not None
                prompt = supervisor_prompt(state["nodes"][node_id], prompt.encode("utf-8"))
            ingress = (
                worker_report_ingress(
                    ledger,
                    address,
                    Path(str(info["report_socket"])),
                    worker_uid=int(str(info["worker_uid"])),
                    worker_gid=int(str(info["worker_gid"])),
                )
                if step == "prompt"
                else nullcontext()
            )

            def start() -> None:
                with lock(directory / "receiver.lock", wait=True):
                    require(not (directory / "stop.json").exists(), "Pilot stop was recorded")
                    if step == "create":
                        prepared = supervisor_request(
                            path, uid, {"action": "prepare", "attempt": asdict(address)}
                        )
                        require(
                            isinstance(prepared, dict)
                            and isinstance(prepared.get("group_identity"), str),
                            "Pilot group reservation is unconfirmed",
                        )
                        node = next(
                            item for item in state["graph"]["nodes"] if item["id"] == node_id
                        )
                        if node["stage"] in {"work", "docs"}:
                            _grant_pilot_writer_scope(
                                ledger, node_id, int(str(info["worker_gid"])), dispatch_id
                            )
                    started = supervisor_request(
                        path,
                        uid,
                        {
                            "action": "start",
                            "attempt": asdict(address),
                            "step": step,
                            "prompt": prompt,
                            **(
                                {"tool_enabled": True}
                                if info["factory_tool_enabled"] is True
                                else {}
                            ),
                        },
                    )
                    require(started == {"started": True}, "Pilot start is unconfirmed")

            response = run_attempt(
                ingress=ingress,
                start=start,
                observe=lambda _: self.await_supervisor_result(address, step),
            )
            require(
                isinstance(response, dict)
                and response.get("attempt") == asdict(address)
                and response.get("step") == step
                and response.get("tool_enabled", False) == info["factory_tool_enabled"]
                and response.get("prompt_sha256")
                == (digest(prompt.encode("utf-8")) if prompt is not None else None)
                and isinstance(response.get("exit_code"), int)
                and isinstance(response.get("stdout"), str)
                and isinstance(response.get("stderr"), str),
                "Linux pilot supervisor returned an invalid result",
            )
            assert isinstance(response, dict)
            stdout.write(response["stdout"])
            stderr.write(response["stderr"])
            return subprocess.CompletedProcess(argv, response["exit_code"])
        return subprocess.run(
            argv,
            cwd=cwd,
            stdout=stdout,
            stderr=stderr,
            check=check,
            env={
                **os.environ,
                CONTROL: str(directory),
                "FACTORY_PILOT_NODE": node_id,
                "FACTORY_PILOT_DISPATCH": dispatch_id,
            },
            text=True,
        )

    def resume_managed_prompt(self, node_id: str) -> None:
        ledger, supervisor = self.ledger, self.supervisor
        prepare_managed_pilot_session(ledger, node_id)
        current = ledger.read()["nodes"][node_id]
        if (
            supervisor is not None
            and current["status"] == "running"
            and current.get("prompt_submitted")
            and current.get("submission") is None
        ):
            address = _attempt_address(ledger, node_id)
            _, _, info = supervisor
            try:
                with worker_report_ingress(
                    ledger,
                    address,
                    Path(str(info["report_socket"])),
                    worker_uid=int(str(info["worker_uid"])),
                    worker_gid=int(str(info["worker_gid"])),
                ):
                    response = self.await_supervisor_result(address, "prompt")
            except PilotPromptAwaitingCessation:
                pass
            except OSError, ValueError:
                ledger.unknown(
                    node_id,
                    "Original supervisor prompt outcome is unconfirmed",
                    expected_dispatch=address.dispatch_id,
                )
            else:
                self.restore_supervisor_prompt(address, response)

    def reconcile(self, node_id: str, transport: TransportRunner) -> None:
        ledger, directory, supervisor = self.ledger, self.directory, self.supervisor
        current = ledger.read()["nodes"][node_id]
        if current["status"] in {"unknown", "done", "blocked"}:
            if (
                supervisor is not None
                and current["status"] == "unknown"
                and not (directory / "stop.json").exists()
            ):
                self.restore_interrupted_prompt(node_id)
            release = (
                partial(_release_managed_worker, ledger, observer=AcpxCessationObserver())
                if self.binding.worker_scope is not None
                else None
            )
            if reconcile_pilot_attempt(
                ledger, node_id, seal_report=supervisor is not None, release=release
            ):
                drive_pilot_attempt(
                    ledger,
                    node_id,
                    run=transport,
                    pilot_tool=bool(supervisor and supervisor[2]["factory_tool_enabled"]),
                    managed_linux=supervisor is not None,
                )
                final = ledger.read()["nodes"][node_id]
                if (
                    supervisor is not None
                    and release is None
                    and final["status"] in {"done", "blocked"}
                    and final.get("handle")
                ):
                    from factory.isolated_runs.linux_supervisor import supervisor_request

                    node = next(
                        item for item in ledger.read()["graph"]["nodes"] if item["id"] == node_id
                    )
                    if node["stage"] in {"work", "docs"}:
                        _freeze_pilot_writer_scope(ledger, node_id)
                    path, uid, _ = supervisor
                    address = _attempt_address(ledger, node_id)
                    response = supervisor_request(
                        path, uid, {"action": "release", "attempt": asdict(address)}
                    )
                    require(response == {"released": True}, "Pilot release is unconfirmed")
                    require(
                        _attempt_address(ledger, node_id) == address,
                        "Pilot attempt changed during release",
                    )

    def drive(self, node_id: str) -> bool:
        ledger = self.ledger
        managed = self.binding.worker_scope is not None
        pilot_transport = partial(self.transport, node_id)
        with use_environment(self.environment):
            if managed:
                self.resume_managed_prompt(node_id)
            while True:
                try:
                    drive_pilot_attempt(
                        ledger,
                        node_id,
                        run=pilot_transport,
                        pilot_tool=bool(
                            self.supervisor and self.supervisor[2]["factory_tool_enabled"]
                        ),
                        managed_linux=self.supervisor is not None,
                    )
                    break
                except PilotPromptAwaitingCessation:
                    break
                except ValueError as exc:
                    if "QUEUED_CAPACITY" not in str(exc):
                        raise
                    if managed:
                        return True
                    time.sleep(0.5)
            self.reconcile(node_id, pilot_transport)
        return False


def _drive_supervised_pilot(ledger: Ledger, state: State, drive: Callable[[str], bool]) -> None:
    candidates = [
        node["id"] for node in state["graph"]["nodes"] if node["stage"] in {"work", "verify"}
    ]
    launched: set[str] = set()
    for node_id in candidates:
        current = ledger.read()["nodes"][node_id]
        if current["status"] in {"reserved", "running", "unknown", "done", "blocked"}:
            launched.add(node_id)
            drive(node_id)
    while True:
        ready = ledger.next_actions()["assignment_tickets"]
        ready_node = next(
            (item for item in candidates if item in ready and item not in launched), None
        )
        if ready_node is None:
            break
        launched.add(ready_node)
        drive(ready_node)


def _drive_legacy_pilot(ledger: Ledger, work: list[str], drive: Callable[[str], bool]) -> None:
    submitted: set[str] = set()
    with ThreadPoolExecutor(max_workers=len(work)) as executor:
        futures: set[Future[bool]] = set()
        while True:
            ready = ledger.next_actions()["assignment_tickets"]
            for node_id in work:
                if node_id in ready and node_id not in submitted:
                    submitted.add(node_id)
                    futures.add(executor.submit(drive, node_id))
            if not futures:
                break
            done, futures = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                future.result()


def _initialize_pilot_ledger(
    ledger: Ledger, binding: Binding, graph: object | None, sandbox: dict[str, object] | None
) -> None:
    frozen = binding.intake
    if binding.local_generation is not None:
        graph, candidate = receiver_prepare.installed_candidate(ledger.root, binding)
    else:
        candidate = load_config(binding_config(binding))
        if frozen is not None:
            graph = load_run_intake(ledger.root, binding.config_path, frozen)
    require(graph is not None, "Managed Runtime needs a bound graph")
    assert graph is not None
    expanded = expand_intake_checks(graph, candidate)
    if binding.worker_scope is not None:
        for task in expanded["tasks"].values():
            require_managed_checks(task["required_checks"])
    if binding.native_local:
        from factory.isolated_runs.macos_worker import validate_native_local_routes

        validate_native_local_routes(expanded, candidate)
    if sandbox is not None:
        receiver_prepare.validate_supervised_routes(
            expanded,
            candidate,
            (sandbox["connection"], sandbox["model"], sandbox["effort"]),
            environment="OpenSandbox",
        )
    elif binding.mode == "container":
        from factory.isolated_runs.linux_supervisor import docker_configuration

        detached = binding.detached_runtime_sha256 is not None
        scope = binding.worker_scope
        assert scope is not None or not detached
        image_profile = docker_configuration(
            scope.model_dump(mode="json") if detached and scope is not None else {},
            detached=detached,
        )
        receiver_prepare.validate_supervised_routes(
            expanded,
            candidate,
            (image_profile.connection, image_profile.model, image_profile.effort),
        )
    ledger.init(
        expanded,
        candidate,
        pilot_bundle_sha256=binding.pilot_bundle_sha256,
        accepted_sources=frozen.graph["sources"] if frozen is not None else None,
        managed_intake_sha256=frozen.graph_sha256 if frozen is not None else None,
        parallel_worktree=receiver_prepare.parallel_local_worktree(ledger.root, binding),
    )


class _LocalLedger(Ledger):
    """Wait for short journal transactions from concurrent Local attempts."""

    def locked(self, *, wait: bool = False) -> AbstractContextManager[None]:
        return super().locked(wait=True)


def _pilot_sandbox(directory: Path, binding: Binding) -> tuple[Path, int, dict[str, object]] | None:
    sandbox = (
        receiver_prepare.sandbox_supervisor(directory, binding) if binding.opensandbox else None
    )
    if binding.mode == "container" and not binding.opensandbox:
        receiver_prepare.start_docker_supervisor(directory, binding)
    return sandbox


def _check_local_start(root: Path, binding: Binding) -> None:
    if binding.local_generation is None:
        return
    require(binding.native_local, "Installed receiver requires the bound Native Local route")
    graph, config = receiver_prepare.installed_candidate(root, binding)
    recorded = receiver_read.journal(root, binding)
    if recorded is None or recorded["status"] == "active":
        receiver_prepare.require_installed_runtime_qualification(
            root, binding.mode, graph, config, remote=binding.opensandbox
        )


def _local_question_driver(
    ledger: Ledger, directory: Path, binding: Binding, workers: ThreadPoolExecutor
) -> Callable[[str], bool]:
    from factory.isolated_runs.macos_worker import claim_attempt, drive_attempt
    from factory.isolated_runs.task_result import TaskRevalidationRequired

    active: dict[str, tuple[str, Future[None]]] = {}

    def drive(node_id: str) -> bool:
        state = ledger.read()
        node = state["nodes"][node_id]
        definition = next(node for node in state["graph"]["nodes"] if node["id"] == node_id)
        ticket = next_ticket(state, node_id) if node["status"] == "pending" else node["dispatch_id"]
        if node_id in active and active[node_id][0] != ticket:
            # A revision may make this node pending again after its previous
            # attempt settled. Collect the old result before starting that ticket.
            _, previous = active.pop(node_id)
            previous.result()
        if node_id not in active:
            parallel = private_writer(state, definition)
            if parallel and node["status"] == "pending":
                try:
                    claim_attempt(ledger, directory, node_id)
                except TaskRevalidationRequired as exc:
                    _hold_task_checkout(ledger, node_id, str(exc))
                    return False
                except ValueError as exc:
                    if not str(exc).startswith("QUEUED_"):
                        raise
                    return True
            active[node_id] = (
                ticket,
                workers.submit(
                    copy_context().run,
                    drive_attempt,
                    _LocalLedger(ledger.root) if parallel else ledger,
                    directory,
                    binding,
                    node_id,
                ),
            )
        _, attempt = active[node_id]
        if private_writer(state, definition) and not attempt.done():
            return True
        while not wait((attempt,), timeout=0.25).done:
            state = ledger.read()
            if any(
                question["node_id"] == node_id
                and question["delivery"] in {"open", "saved", "unknown"}
                and question_is_current(state, question)
                for question in state.get("pilot_questions", {}).values()
            ):
                return True
        del active[node_id]
        try:
            attempt.result()
        except ValueError as exc:
            if not str(exc).startswith("QUEUED_"):
                raise
            return True
        return False

    return drive


def _hold_task_checkout(ledger: Ledger, node_id: str, reason: str) -> None:
    with mutation(ledger.root), ledger.locked(wait=True):
        state = ledger.read()
        require(state["nodes"][node_id]["status"] == "pending", "Task checkout hold is stale")
        task = next(node["task"] for node in state["graph"]["nodes"] if node["id"] == node_id)
        state.setdefault("escalation_stops", {})[task] = {
            "node_id": node_id,
            "kind": "environment",
            "cause": "recovery",
            "decision": "blocked",
            "reason": reason,
            "budget_exhausted": False,
        }
        ledger.save(state, "task_checkout_held", task=task, node=node_id, reason=reason)


def revalidate_task_checkouts(directory: Path, ledger: Ledger, state: State) -> None:
    """Under both recovery locks, revisit only pending private writers held by preparation."""
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.task_result import revalidate_held_writer

    if state["status"] != "active" or state.get("pause_reason"):
        return
    holds = {
        (event.get("task"), event.get("node"), event.get("reason"))
        for event in state["events"]
        if event["event"] == "task_checkout_held"
    }
    writers = {
        node["id"]: node["task"] for node in state["graph"]["nodes"] if private_writer(state, node)
    }
    run = Registry(ledger.root).get(state["run_id"])
    for task, stop in tuple(state.get("escalation_stops", {}).items()):
        node_id = stop["node_id"]
        if (
            writers.get(node_id) != task
            or (task, node_id, stop["reason"]) not in holds
            or (
                stop["kind"],
                stop["cause"],
                stop["decision"],
            )
            != ("environment", "recovery", "blocked")
            or state["nodes"][node_id]["status"] != "pending"
        ):
            continue
        try:
            revalidate_held_writer(directory, run, state, task)
        except (Invalid, OSError) as exc:
            ledger.save(state, "task_checkout_rejected", task=task, node=node_id, reason=str(exc))
            continue
        del state["escalation_stops"][task]
        ledger.save(state, "task_checkout_released", task=task, node=node_id)


def start_pilot(directory: Path, binding: Binding, graph: object | None) -> None:
    root = Path(binding.workspace)
    if binding.mode == "shared":
        check_shared_checkout(root)
    pilot_environment = binding_rules.bound_environment(directory, binding)
    with use_environment(pilot_environment), ThreadPoolExecutor() as local_workers:
        # A Shared worker can still finalize after its owner question yields to the driver.
        local_shared = (
            binding.native_local and binding.mode == "shared" and binding.worker_scope is not None
        )
        concurrent = local_shared or receiver_prepare.parallel_local_worktree(root, binding)
        ledger = _LocalLedger(root) if concurrent else Ledger(root)
        _check_local_start(root, binding)
        sandbox = _pilot_sandbox(directory, binding)
        if not ledger.runs.has_current(root):
            _initialize_pilot_ledger(ledger, binding, graph, sandbox[2] if sandbox else None)
        state = ledger.read()
        receiver_read.validate_pilot_journal(state, binding)
        if state["status"] != "active":
            atomic_json(directory / "receiver.exited", {"exit_code": 0, "session": None})
            return
        work = [node["id"] for node in state["graph"]["nodes"] if node["stage"] == "work"]
        if binding.worker_scope is None:
            require(bool(work), "Pilot requires a work assignment")
        supervisor = None
        if binding.native_local:
            from factory.isolated_runs.macos_worker import (
                recover_interrupted_attempts,
                validate_native_local_routes,
            )

            validate_native_local_routes(state["graph"], state["config"])
            with use_environment(pilot_environment):
                recover_interrupted_attempts(ledger, directory, binding)
            state = ledger.read()
            if state["status"] != "active":
                atomic_json(directory / "receiver.exited", {"exit_code": 0, "session": None})
                return

            drive = _local_question_driver(ledger, directory, binding, local_workers)
        else:
            if binding.detached_runtime_sha256 is not None:
                sandbox = receiver_prepare.bound_pilot_supervisor(
                    directory, binding, pilot_environment
                )
            supervisor = receiver_prepare.qualify_pilot_supervisor(
                ledger, pilot_environment, shared=binding.mode == "shared", sandbox=sandbox
            )
            if binding.worker_scope is not None:
                require(
                    supervisor is not None,
                    "Managed Runtime requires the qualified Linux supervisor",
                )
            drive = PilotReceiver(ledger, directory, binding, supervisor, pilot_environment).drive

        if binding.worker_scope is not None:
            assert supervisor is not None or binding.native_local

            def finalize_worktree() -> None:
                current = ledger.read()
                require(
                    not pilot_stop_pending(current)
                    and not receiver_reviews.managed_review_pending(root, current),
                    "Worktree worker cessation is unproved",
                )
                summary = {
                    "shared": "Shared checkout accepted",
                    "worktree": "Managed Worktree accepted",
                    "container": "OpenSandbox accepted"
                    if binding.opensandbox
                    else "Docker accepted",
                }[binding.mode]
                ledger.archive_managed_worktree(summary)

            def escalate_worktree(reason: str) -> None:
                receiver_commands.ask(root, reason)

            def review_drive(review_id: str) -> Literal["progress", "waiting", "held"]:
                assert supervisor is not None
                return receiver_reviews.drive_linux_review(ledger, directory, supervisor, review_id)

            while not (directory / "stop.json").is_file():
                checkpoint = len(ledger.read()["events"])
                drive_managed_worktree_graph(
                    ledger,
                    drive,
                    stopped=(directory / "stop.json").is_file,
                    finalize=finalize_worktree,
                    await_admission=lambda: time.sleep(0.5),
                    drive_review=partial(
                        receiver_reviews.drive_local_review, ledger, directory, binding
                    )
                    if binding.native_local
                    else review_drive,
                    escalate=escalate_worktree,
                )
                with lock(directory / "receiver.lock", wait=True):
                    current = ledger.read()
                    if any(
                        event["event"] == "task_checkout_released"
                        for event in current["events"][checkpoint:]
                    ):
                        continue
                    if current.get("isolated_question") is None:
                        atomic_json(
                            directory / "receiver.exited", {"exit_code": 0, "session": None}
                        )
                        return
                while not (directory / "stop.json").is_file():
                    answer = read_answer(directory)
                    if answer is not None and receiver_commands.record_isolated_answer(
                        directory, binding, answer
                    ):
                        break
                    time.sleep(0.5)
        elif supervisor is not None:
            _drive_supervised_pilot(ledger, state, drive)
        elif len(work) == 1:
            drive(work[0])
        else:
            _drive_legacy_pilot(ledger, work, drive)
        atomic_json(directory / "receiver.exited", {"exit_code": 0, "session": None})
