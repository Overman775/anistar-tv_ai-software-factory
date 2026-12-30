"""The receiver's run identity and ordering boundary inside the working environment."""

import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from pydantic import Field

from factory.contracts.admission import WorkerBinding, WorkerConfirmation, WorkerScope, WorkerTicket
from factory.contracts.runs import RunAddress
from factory.environment import ISOLATED_CONTROL, settings
from factory.isolated_runs.contracts import (
    SHA256,
    Answer,
    CollectionGrant,
    Commit,
    FrozenIntake,
    InputText,
    Mode,
    Record,
    Request,
    Run,
    RunID,
    TerminalAuthority,
)
from factory.isolated_runs.hosts import QUALIFICATION_ORIGIN, HostTarget
from factory.locations import CopyGrant, CopyToken, ProjectLocations, copy_grant
from factory.paths import ISOLATED_RUN_MEMORY
from factory.runtime.contracts import Config, GraphTopology, State, agent_key
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    digest,
    graph_identity,
    lock,
    relative,
    require,
)

CONTROL = ISOLATED_CONTROL


def run_directory(root: Path, run_id: str) -> Path:
    from factory.database.sqlite.adapter import storage_directory

    return storage_directory(root, f"{ISOLATED_RUN_MEMORY}/{run_id}", control=True)


def installed_route_unavailable(remote: bool) -> str:
    route = "OpenSandbox" if remote else "Docker"
    return f"EXECUTION_ROUTE_UNAVAILABLE: Installed {route} execution is not qualified."


def require_installed_local_mode(mode: Mode, *, remote: bool) -> None:
    """The native receiver must never handle a detached launch."""
    require(not remote and mode in {"shared", "worktree"}, installed_route_unavailable(remote))


def require_installed_container(
    request: Request, image: str | None, credentials: tuple[str, ...], auth_file: str | None
) -> None:
    """Reject unsupported requests before selecting a host or consulting a provider."""
    remote = request.host is not None
    require(
        sys.platform == "linux"
        and request.mode in {None, "container"}
        and request.predecessor is None
        and request.delivery is None
        and request.snapshot is None
        and not request.include
        and not credentials
        and auth_file is None
        and image is not None
        and (
            re.fullmatch(r"sha256:[0-9a-f]{64}", image)
            or remote
            and re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image)
        ),
        installed_route_unavailable(remote),
    )


def require_installed_target(target: HostTarget, image: str | None) -> None:
    profile = target.qualification
    require(
        target.origin == QUALIFICATION_ORIGIN
        and target.ca_path
        and profile is not None
        and profile.codex_lease is None
        and profile.image == image
        and re.fullmatch(r"sha256:[0-9a-f]{64}", profile.image_id)
        and (image == profile.image_id or "@" in profile.image),
        installed_route_unavailable(True),
    )


def require_installed_local_run(run: Run) -> None:
    remote = run.target is not None
    require_installed_local_mode(run.mode, remote=remote)
    require(
        run.detached_approval is None
        and run.request.mode != "container"
        and run.request.host is None,
        installed_route_unavailable(remote),
    )


def require_installed_run(run: Run) -> None:
    """Recheck the persisted route before retry, admission and Runtime access."""
    if run.mode != "container":
        require_installed_local_run(run)
        return
    target = run.target
    remote = target is not None
    require_installed_container(
        run.request, run.image, run.credential_names, run.codex_auth_file_env
    )
    approval = run.detached_approval
    require(
        approval is not None
        and run.intake is not None
        and run.intake.proposal_id == run.request.task
        and run.collection is not None
        and run.collection.policy_sha256 == approval.owner_policy_sha256
        and run.pilot_bundle_sha256 is None
        and run.overlay_sha256 is None
        and run.private_input is None
        and run.predecessor is None
        and run.base is not None
        and run.base.commit == run.original_head,
        installed_route_unavailable(remote),
    )
    if target is None:
        require(
            run.request.host is None
            and run.sandbox_approval is None
            and run.docker_approval is not None
            and run.docker_approval.endpoint.startswith("unix:///"),
            installed_route_unavailable(False),
        )
    else:
        require(
            run.request.host == target.name
            and run.docker_approval is None
            and run.sandbox_approval is not None
            and run.answer_timeout is not None,
            installed_route_unavailable(True),
        )
        require_installed_target(target, run.image)


def _matches_supervisor(
    config: Config, profile_id: str, qualified: tuple[object, object, object]
) -> bool:
    profile = config["profiles"][profile_id]
    model = config["models"][profile["model"]]
    route = profile.get("connection"), model.get("id"), model.get("effort")
    return profile["runner"] == "acpx" and route == qualified


def validate_review_route(
    config: Config,
    role: str,
    qualified: tuple[object, object, object],
    *,
    environment: str = "Docker",
) -> None:
    profile_id = config["_defaults"].get(role)
    require(profile_id is not None, f"Missing {environment} Review profile for {role}")
    assert profile_id is not None
    profile = config["profiles"][profile_id]
    require(
        _matches_supervisor(config, profile_id, qualified)
        and profile["capabilities"]["read"]
        and not profile["capabilities"]["edit"]
        and not profile["capabilities"]["web"]
        and not profile.get("mcp"),
        f"{environment} Review role {role} ({profile_id}) differs from the qualified read-only supervisor profile",
    )


def validate_supervised_routes(
    graph: GraphTopology,
    config: Config,
    qualified: tuple[object, object, object],
    *,
    environment: str = "Docker",
) -> None:
    agents = [
        graph["agents"][agent_key(node)] for node in graph["nodes"] if node["agent"] is not None
    ]
    profiles = {agent["profile"] for agent in agents}
    checked: set[str] = set()
    while profiles:
        profile_id = min(profiles)
        profiles.remove(profile_id)
        require(
            _matches_supervisor(config, profile_id, qualified),
            f"Bound graph selects an unsupported {environment} worker profile: {profile_id}",
        )
        checked.add(profile_id)
        escalation = config["profiles"][profile_id].get("escalation")
        if (
            escalation
            and (target := escalation["to"]) in config["profiles"]
            and target not in checked
        ):
            profiles.add(target)
    launch = config.get("implement", {}).get("review_launch", "auto")
    if launch == "auto" and any(agent["role"] == "verifier" for agent in agents):
        for role in ("judge", "reviewer"):
            validate_review_route(config, role, qualified, environment=environment)


def require_image_workers(graph: GraphTopology, config: Config, *, remote: bool) -> None:
    """All selected assignments must fit one supervisor. The image verifies its actual tuple."""
    for node in graph["nodes"]:
        if node["agent"] is None:
            continue
        agent = graph["agents"][agent_key(node)]
        profile = config["profiles"][agent["profile"]]
        model = config["models"][profile["model"]]
        require(model["id"] and model.get("effort"), installed_route_unavailable(remote))
        try:
            validate_supervised_routes(graph, config, ("image-acp", model["id"], model["effort"]))
        except Invalid as exc:
            raise Invalid(installed_route_unavailable(remote)) from exc
        return


def native_local_route(mode: Mode, *, installed: bool, has_intake: bool, remote: bool) -> bool:
    """Select native Local from the durable binding, before checking host availability."""
    return (
        mode in {"shared", "worktree"}
        and has_intake
        and not remote
        # Preserve the pre-installation macOS route. Non-installed Linux remains supervised.
        and (installed or sys.platform == "darwin")
    )


class Binding(Record):
    run_id: RunID
    workspace: str
    config_path: str
    task: InputText
    mode: Mode
    profile_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    collection: CollectionGrant | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    opensandbox: bool = False
    sandbox_worker_groups: bool = False
    overlay_sha256: str | None = None
    answer_timeout: Annotated[int, Field(gt=0)] | None = None
    source_branch: str | None = None
    resource_id: str | None = None
    start_attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None
    pilot_bundle_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    intake: FrozenIntake | None = None
    worker_scope: WorkerScope | None = None
    base_sha: Commit | None = None
    review_policy_base_sha: Commit | None = None
    local_generation: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    copy_token: CopyToken | None = None
    terminal_authority: TerminalAuthority | None = None
    docker_runtime_sha256: SHA256 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    opensandbox_runtime_sha256: SHA256 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def detached_runtime_sha256(self) -> str | None:
        return self.opensandbox_runtime_sha256 if self.opensandbox else self.docker_runtime_sha256

    @property
    def native_local(self) -> bool:
        return (
            self.pilot_bundle_sha256 is None
            and self.worker_scope is not None
            and native_local_route(
                self.mode,
                installed=self.local_generation is not None,
                has_intake=self.intake is not None,
                remote=self.opensandbox,
            )
        )

    @property
    def runtime_sha256(self) -> str | None:
        return self.intake.graph_sha256 if self.intake is not None else self.pilot_bundle_sha256


def managed_run(run: Run) -> bool:
    return run.intake is not None or run.pilot_bundle_sha256 is not None


def receiver_binding(
    run: Run,
    workspace: str,
    *,
    locations: ProjectLocations | None,
    project_id: Callable[[], str | None],
    resource_id: str | None = None,
    sandbox_worker_groups: bool = False,
) -> Binding:
    """Derive the same startup identity on Control and the installed Local receiver."""
    grant = run.copy_grant
    detached = run.detached_approval
    if locations is not None and detached is None:
        require(
            grant is not None and grant.checkout.root.directory == Path(workspace),
            "Installed receiver requires the physical checkout reservation",
        )
        assert grant is not None
        require(
            grant == copy_grant(locations, grant.checkout, run.id),
            "Installed receiver has another reservation owner",
        )
        grant.verify()
    worker_scope = None
    if managed_run(run):
        factory_id = project_id()
        expected_resource = resource_id if run.mode == "container" else workspace
        require(
            factory_id is not None
            and run.resource_id == expected_resource
            and expected_resource is not None
            and run.start_attempt_id is not None,
            "Managed Runtime needs the recorded Control start identity",
        )
        assert factory_id is not None and run.start_attempt_id is not None
        assert expected_resource is not None
        worker_scope = WorkerScope(
            address=RunAddress(factory_id=factory_id, run_id=run.id),
            resource_id=expected_resource,
            start_attempt_id=run.start_attempt_id,
        )
    generation = None
    if locations is not None and detached is None:
        from factory.isolated_runs.service import launch_generation

        generation = launch_generation(locations.installation)
        if run.private_input is not None:
            require(
                generation == run.private_generation,
                "Private Worktree requires the installed generation approved at submission",
            )
    return Binding(
        run_id=run.id,
        workspace=workspace,
        config_path=run.config_path,
        task=run.request.task,
        mode=run.mode,
        profile_id=run.profile_id,
        collection=run.collection,
        opensandbox=run.target is not None,
        sandbox_worker_groups=sandbox_worker_groups,
        overlay_sha256=run.overlay_sha256,
        answer_timeout=run.answer_timeout,
        source_branch=run.source_branch,
        resource_id=resource_id,
        start_attempt_id=run.start_attempt_id if worker_scope is not None and resource_id else None,
        pilot_bundle_sha256=run.pilot_bundle_sha256,
        intake=run.intake,
        worker_scope=worker_scope,
        base_sha=run.base.commit if worker_scope is not None and run.base else None,
        review_policy_base_sha=(
            run.original_head
            if worker_scope is not None and run.private_input is not None
            else None
        ),
        local_generation=generation,
        copy_token=grant.token if grant is not None and detached is None else None,
        terminal_authority=run.terminal_authority if worker_scope is not None else None,
        docker_runtime_sha256=(docker.runtime_sha256 if (docker := run.docker_approval) else None),
        opensandbox_runtime_sha256=(
            sandbox.runtime_sha256 if (sandbox := run.sandbox_approval) else None
        ),
    )


def pilot_binding(binding: Binding) -> bool:
    if binding.task.startswith("factory-pilot:") or binding.pilot_bundle_sha256 is not None:
        require(
            binding.pilot_bundle_sha256 is not None
            and binding.task == "factory-pilot:sha256:" + binding.pilot_bundle_sha256,
            "Pilot binding changed",
        )
        return True
    return False


def programmatic(binding: Binding) -> bool:
    if binding.intake is None:
        return pilot_binding(binding)
    require(
        binding.task == binding.intake.proposal_id
        and binding.pilot_bundle_sha256 is None
        and binding.worker_scope is not None,
        "Managed input differs from the run binding",
    )
    return True


def bound_environment(directory: Path, binding: Binding) -> dict[str, str]:
    environment = {**settings(), CONTROL: str(directory)}
    if binding.mode == "container" and binding.worker_scope is not None:
        environment.update(
            FACTORY_LINUX_SUPERVISOR_SOCKET="/run/overfactory/supervisor.sock",
            FACTORY_LINUX_SUPERVISOR_UID="0",
        )
    return environment


class TerminalIntent(Record):
    binding_sha256: SHA256
    base: Commit
    ref: str
    tree: Commit
    commit: Commit
    scope: tuple[str, ...]
    paths: tuple[str, ...]
    summary: InputText
    commit_time: int | None = None


def read_terminal_intent(directory: Path, binding: Binding) -> TerminalIntent | None:
    path = relative(directory, "terminal.json")
    if not path.is_file():
        return None
    result = TerminalIntent.model_validate_json(path.read_bytes())
    require(
        result.binding_sha256 == graph_identity(binding.model_dump(mode="json"))
        and result.base == binding.base_sha,
        "Terminal intent does not match the authorized run binding",
    )
    return result


def record_terminal_intent(directory: Path, intent: TerminalIntent) -> None:
    path = relative(directory, "terminal.json")
    require(not path.exists(), "The terminal intent was already recorded")
    atomic_json(path, intent.model_dump(mode="json"))
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def runtime_fingerprint(state: State) -> str | None:
    return state.get("managed_intake_sha256") or state.get("pilot_bundle_sha256")


class TaskDispatch(Record):
    task: str
    node: str
    grant: CopyGrant
    input_sha256: SHA256
    generation: int
    operation_key: SHA256


class Lease(Record):
    run_id: RunID
    dispatch: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    pool: str
    review_id: Annotated[str, Field(pattern=r"^code-review-[0-9a-f]{28}$")] | None = None
    task_copy: TaskDispatch | None = None

    def fingerprint(self) -> str:
        omit = {"task_copy"} if self.task_copy is None else set()
        return digest(self.model_dump_json(exclude=omit).encode())


def review_transport_node(review_id: str, node_id: str) -> str:
    return "review-" + graph_identity([review_id, node_id])[:24]


def worker_ticket(scope: WorkerScope, lease: Lease) -> WorkerTicket:
    require(scope.address.run_id == lease.run_id, "Worker request belongs to another run")
    if lease.task_copy is not None:
        require(lease.review_id is None, "Review cannot acquire a task checkout")
        scope = scope.model_copy(update={"resource_id": lease.task_copy.grant.checkout.root.path})
    return WorkerTicket(
        scope=scope,
        dispatch_id=lease.dispatch,
        pool=lease.pool,
        fingerprint=lease.fingerprint(),
    )


def request_worker(
    run_id: str,
    dispatch: str,
    pool: str,
    *,
    review_id: str | None = None,
    task_copy: TaskDispatch | None = None,
) -> None:
    control = control_directory()
    require(control is not None, "Isolated worker needs an active run binding")
    assert control is not None
    leases = control / "leases"
    leases.mkdir(mode=0o700, exist_ok=True)
    request = Lease(
        run_id=run_id, dispatch=dispatch, pool=pool, review_id=review_id, task_copy=task_copy
    )
    path = leases / f"{dispatch}.request"
    if path.is_file():
        require(Lease.model_validate_json(path.read_bytes()) == request, "Worker request changed")
    else:
        atomic_json(path, request.model_dump(mode="json"))
    receipt = leases / f"{dispatch}.granted"
    require(receipt.is_file(), "QUEUED_CAPACITY: retry this assignment ticket after host admission")
    require(Lease.model_validate_json(receipt.read_bytes()) == request, "Worker lease mismatch")


def task_ticket(
    directory: Path, binding: Binding, dispatch: str
) -> tuple[TaskDispatch, WorkerTicket] | None:
    path = relative(directory, f"leases/{dispatch}.request")
    if not path.exists():
        return None
    lease = Lease.model_validate_json(path.read_bytes())
    if lease.task_copy is None:
        return None
    require(
        binding.mode == "worktree"
        and binding.local_generation is not None
        and binding.worker_scope is not None
        and lease.dispatch == dispatch,
        "Task worker requires the bound installed Worktree",
    )
    assert binding.worker_scope is not None
    lease.task_copy.grant.verify()
    return lease.task_copy, worker_ticket(binding.worker_scope, lease)


def require_worker_confirmation(
    run_id: str, dispatch: str, node_id: str, handle: str, generation: int
) -> None:
    control = control_directory()
    if control is None:
        return
    scope = read_binding(control).worker_scope
    if scope is None:
        return
    require(scope.address.run_id == run_id, "Worker confirmation belongs to another run")
    leases = control / "leases"
    path = leases / f"{dispatch}.bound"
    require(not path.is_symlink(), "Unsafe worker confirmation file")
    require(path.is_file(), "QUEUED_CAPACITY: awaiting Control confirmation of worker binding")
    grant = leases / f"{dispatch}.granted"
    require(not grant.is_symlink(), "Unsafe worker grant file")
    ticket = worker_ticket(scope, Lease.model_validate_json(grant.read_bytes()))
    expected = WorkerConfirmation(
        ticket=ticket,
        binding=WorkerBinding(node_id=node_id, handle=handle, generation=generation),
    )
    require(
        ticket.dispatch_id == dispatch
        and WorkerConfirmation.model_validate_json(path.read_bytes()) == expected,
        "Worker confirmation differs from the current dispatch",
    )


def read_binding(directory: Path) -> Binding:
    from factory.project.profile_io import bound_project_locations

    binding = Binding.model_validate_json(relative(directory, "start.json").read_bytes())
    require(
        binding.local_generation is None or bound_project_locations() is not None,
        "Installed receiver requires the authenticated project binding",
    )
    return binding


def control_directory() -> Path | None:
    path = settings().get(CONTROL)
    return Path(path) if path else None


def overlay_path(path: str) -> bool:
    return path == "AGENTS.md" or (
        path.startswith(".factory/")
        and not path.startswith((".factory/.venv/", ".factory/memory/"))
    )


def _binding_config(root: Path, binding: Binding) -> Path:
    from factory.project.profile_io import bound_project_locations
    from factory.runtime.workflow_config import control_config_path

    if binding.detached_runtime_sha256 is not None or bound_project_locations(root) is not None:
        return control_config_path(root, binding.config_path)
    return root / binding.config_path


def binding_config(binding: Binding) -> Path:
    return _binding_config(Path(binding.workspace), binding)


def _managed_binding(root: Path, config: str) -> Binding | None:
    control = control_directory()
    if control is None:
        return None
    binding = read_binding(control)
    require(
        Path(binding.workspace) == root and _binding_config(root, binding) == Path(config),
        "Implement workspace or configuration differs from the isolated run binding",
    )
    return binding


def source_binding(root: Path) -> Binding | None:
    """Read the controller-issued binding for this specific Runtime checkout."""
    control = control_directory()
    if control is None:
        return None
    binding = read_binding(control)
    return binding if Path(binding.workspace) == root else None


def managed_workspace(root: Path, config: str) -> Mode | None:
    binding = _managed_binding(root, config)
    return binding.mode if binding is not None else None


def managed_worker_admission(root: Path, config: str) -> bool:
    binding = _managed_binding(root, config)
    return binding is not None and (binding.mode != "shared" or binding.worker_scope is not None)


def require_copy_grant(root: Path, binding: Binding | None = None) -> None:
    from factory.project.profile_io import bound_project_locations

    locations = bound_project_locations(root)
    if locations is None:
        return
    control = control_directory()
    require(
        control is not None and locations.run_id is not None,
        "Installed execution needs a run reservation",
    )
    assert control is not None and locations.run_id is not None
    binding = binding if binding is not None else read_binding(control)
    grant = copy_grant(locations, locations.workspace, locations.run_id)
    require(
        binding.local_generation is not None
        and binding.run_id == locations.run_id
        and binding.copy_token == grant.token,
        "Installed execution reservation changed",
    )
    grant.verify()


@contextmanager
def mutation(root: Path, *, config: str | None = None) -> Iterator[str | None]:
    """Serialize a managed Implement mutation against the receiver's stop."""
    control = control_directory()
    if control is None:
        require_copy_grant(root)
        yield None
        return
    with lock(control / "receiver.lock", wait=True):
        binding = read_binding(control)
        require(Path(binding.workspace) == root, "Implement workspace differs from run binding")
        if config is not None:
            require(
                _binding_config(root, binding) == Path(config),
                "Implement configuration differs from run binding",
            )
        require(not (control / "stop.json").exists(), "Stop was recorded for this run")
        require_copy_grant(root, binding)
        yield binding.run_id


def read_answer(directory: Path) -> Answer | None:
    path = directory / "answer.json"
    return Answer.model_validate_json(path.read_bytes()) if path.is_file() else None
