"""Select a project and capture the inputs of an isolated run."""

import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from factory.database.sqlite.adapter import storage_directory, workflow_database_path
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.workflow_db import read_only
from factory.git_environment import checkout_environment
from factory.isolated_runs import worktree_input
from factory.isolated_runs.binding import (
    installed_route_unavailable,
    require_image_workers,
    require_installed_container,
    require_installed_run,
    require_installed_target,
)
from factory.isolated_runs.binding import run_directory as run_directory
from factory.isolated_runs.contracts import (
    Base,
    CollectionGrant,
    DetachedApproval,
    DockerApproval,
    FrozenIntake,
    PullRequestDelivery,
    Request,
    Run,
    WaitSpan,
    graph,
    owned_outputs,
    read_graph,
)
from factory.isolated_runs.delivery import remote_destination
from factory.isolated_runs.git_archive import verify_owner_git_base
from factory.isolated_runs.hosts import HostTarget, control_key_names, select_host
from factory.isolated_runs.probe_deadline import time_left
from factory.isolated_runs.runtime_payload import (
    RuntimePayload,
    detached_runtime_settings,
    select_runtime_payload,
)
from factory.isolated_runs.service import (
    launch_generation,
    protected_directory,
    require_owner,
)
from factory.locations import Installation
from factory.maintenance import reservation
from factory.paths import ISOLATED_RUN_MEMORY
from factory.project.profile_io import bound_project_locations, parse_yaml
from factory.runtime.contracts import Config
from factory.runtime.graph_inputs import (
    ProposedGraph,
    check_intake_retry,
    check_intake_sources,
    freeze_run_intake,
    load_run_intake,
    pin_intake_policy,
    pinned_checkout_files,
    proposal_id,
    publish_run_proposal,
)
from factory.runtime.observability import export_policy
from factory.runtime.workflow_config import (
    METHOD_CONFIG,
    control_config_path,
    load_config,
    pinned_answer_config,
    scoped_checksums,
    validate_installed_settings,
    validate_settings,
)
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    digest,
    graph_identity,
    relative,
    require,
)
from factory.runtime.workspace import controlling_checkout

LAUNCHER = ".factory/tooling/bin/cli"
MEMORY = ISOLATED_RUN_MEMORY
SUBMIT_OPERATOR = "factory.controlSubmitUid"


def git(root: Path, *args: str, umask: int = -1) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        env=checkout_environment(),
        text=True,
        capture_output=True,
        check=False,
        timeout=time_left(),
        umask=umask,
    )
    require(result.returncode == 0, f"Git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.rstrip("\r\n")


def control_root(workspace: str) -> Path:
    root = Path(workspace).resolve()
    require(controlling_checkout(root) == root, "Use the controlling checkout")
    require(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root, "Use the Git root")
    return root


def config_location(root: Path, config: str | None) -> Path:
    bound = bound_project_locations(root)
    if bound is not None:
        path = control_config_path(root, METHOD_CONFIG)
        require(config in (None, METHOD_CONFIG, str(path)), "Use the selected method configuration")
        return path
    config = config if config is not None else ".factory/factory.yaml"
    path = Path(config)
    if path.is_absolute():
        require(path.is_relative_to(root), "Configuration must belong to the controlling checkout")
        path = path.relative_to(root)
    require(path.is_relative_to(".factory"), "Select a configuration under .factory")
    return relative(root, path.as_posix())


def run_config_bytes(path: Path, run: Run) -> bytes | None:
    if run.detached_approval is not None:
        return detached_runtime_settings(path.read_bytes())
    if run.target is not None and run.answer_timeout is not None:
        return pinned_answer_config(path.read_bytes(), run.answer_timeout)
    return None


def prepare_bound_storage(root: Path, *, provision: bool) -> tuple[Path, Path] | None:
    locations = bound_project_locations(root)
    if locations is None:
        return None
    home = locations.installation.home.directory
    owner = os.geteuid()
    protected_directory(home, owner)
    protected_directory(locations.installation.projects, owner)
    protected_directory(locations.control_state, owner, 0o077)
    if locations.run_id is not None:
        protected_directory(locations.state_home.parent, owner, 0o077)
        protected_directory(locations.state_home, owner, 0o077)
    memory = storage_directory(root, ".factory/memory")
    diagnostics = storage_directory(root, ".factory/diagnostics")
    for path in (memory, diagnostics):
        if provision:
            path.mkdir(mode=0o700, exist_ok=True)
        protected_directory(path, owner, 0o077)
    return memory, diagnostics


def check_shared_checkout(root: Path, *, provision: bool = False) -> None:
    from factory.isolated_runs.linux_supervisor import validate_shared_checkout

    require(hasattr(os, "geteuid"), "Shared Runtime requires a protected POSIX checkout")
    validate_shared_checkout(
        root, os.geteuid(), private=prepare_bound_storage(root, provision=provision)
    )


def overlay_digest(root: Path, config: Config) -> str:
    return graph_identity(overlay_checksums(root, config))


def overlay_checksums(root: Path, config: Config) -> dict[str, str]:
    files = scoped_checksums(root, config["_files"])
    if bound_project_locations(root) is not None:
        return files
    for folder in ("project", "review-rules"):
        for file in (root / ".factory" / folder).rglob("*"):
            if file.is_file() and "__pycache__" not in file.parts:
                name = file.relative_to(root).as_posix()
                files[name] = digest(relative(root, name).read_bytes())
    if (root / "AGENTS.md").is_file():
        files["AGENTS.md"] = digest(relative(root, "AGENTS.md").read_bytes())
    return files


def require_submit_operator(root: Path) -> None:
    policy = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "config",
            "--local",
            "--no-includes",
            "--null",
            "--get-all",
            SUBMIT_OPERATOR,
        ],
        env=checkout_environment(),
        capture_output=True,
        check=False,
        timeout=time_left(),
    )
    if policy.returncode == 1 and not (policy.stdout or policy.stderr):
        return
    require(
        policy.returncode == 0 and re.fullmatch(rb"[1-9][0-9]{0,9}\x00", policy.stdout) is not None,
        "Invalid Control SubmitRun operator UID",
    )
    require(
        hasattr(os, "geteuid") and policy.stdout == f"{os.geteuid()}\0".encode("ascii"),
        "Access denied: SubmitRun is restricted to the designated operator",
    )


def _config_name(root: Path, path: Path) -> str:
    return (
        METHOD_CONFIG
        if bound_project_locations(root) is not None
        else path.relative_to(root).as_posix()
    )


def _require_tree_files(root: Path, commit: str, paths: set[str]) -> None:
    if not paths:
        return
    entries = git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", commit, "--", *sorted(paths))
    materialized = {
        entry.split("\t", 1)[1]
        for entry in entries.split("\0")
        if entry.startswith(("100644 blob ", "100755 blob "))
    }
    missing = sorted(paths - materialized)
    require(
        not missing,
        "Pinned policy inputs must be tracked files in the run base: " + ", ".join(missing),
    )


def propose(root: Path, config: str | None, graph_input: ProposedGraph) -> str:
    require_owner(root)
    require_submit_operator(root)
    path = config_location(root, config)
    config_snapshot = load_config(path)
    require(
        config_snapshot.get("implement", {}).get("pilot_bundle_sha256") is None,
        "This configuration is reserved for a diagnostic pilot",
    )
    definition = read_graph(path)
    return publish_run_proposal(
        root, config_snapshot, _config_name(root, path), graph_input, definition
    )


class DirtyCheckout(Invalid):
    """The requested write has no approved Worktree snapshot."""

    def __init__(self, task: str):
        super().__init__("A dirty checkout requires an explicit Worktree preview and snapshot.")
        self.suggestion = {
            "command": "runs preview",
            "task": task,
            "mode": "worktree",
            "writes_to_owner": False,
        }


def _worktree_setup(config: Config) -> tuple[str, ...]:
    return tuple(config["_project"]["data"].get("worktree_setup", ()))


def _snapshot_digest(
    source: worktree_input.WorktreePreview,
    selected: FrozenIntake,
    definition: str,
    setup: tuple[str, ...],
    generation: str,
) -> str:
    locations = bound_project_locations(Path(source.checkout.root))
    assert locations is not None
    return graph_identity(
        [
            source.sha256,
            selected.model_dump(mode="json"),
            digest(definition.encode()),
            list(setup),
            locations.project.local_id,
            generation,
        ]
    )


def preview(
    root: Path, config: str | None, task: str, include: tuple[str, ...]
) -> dict[str, object]:
    require_owner(root)
    require_submit_operator(root)
    locations = bound_project_locations(root)
    require(locations is not None, "Worktree preview requires an installation")
    assert locations is not None
    require(
        include or git(root, "status", "--porcelain", "--untracked-files=normal"),
        "Clean Worktree submissions use the current HEAD directly",
    )
    proposed = proposal_id(task)
    require(proposed is not None, "Use a qualified runs propose input")
    assert proposed is not None
    path = config_location(root, config)
    definition = read_graph(path)
    loaded = load_config(path)
    with read_only():
        intake = freeze_run_intake(
            root, loaded, proposed, config_name=_config_name(root, path), definition=definition
        )
    source = worktree_input.preview(root, include)
    return {
        "mode": "worktree",
        "destination": "private detached Worktree",
        "requires_local_commit": True,
        "snapshot": _snapshot_digest(
            source,
            intake,
            definition,
            _worktree_setup(loaded),
            launch_generation(locations.installation),
        ),
        "base": source.head,
        "included": [entry.path for entry in (*source.tracked, *source.supplemental)],
        "deleted": list(source.deleted),
        "excluded": list(source.excluded),
        "blocked": dict(source.blocked),
        "affected": sorted(
            {name for node in intake.graph["nodes"] for name in node.get("owns", [])}
        ),
    }


def _capture_private(root: Path, prepared: Run, source: worktree_input.WorktreePreview) -> Run:
    # Supplemental bytes stay outside Git and are held only in the protected run directory.
    for index, entry in enumerate(source.supplemental):
        content = worktree_input.read_supplemental(root, entry)
        atomic_json(run_directory(root, prepared.id) / f"input-{index}.json", content.hex())
    captured = worktree_input.capture(root, source, key=prepared.id)
    captured_run = prepared.model_copy(
        update={"base": Base(commit=captured.commit, branch=None), "private_input": captured}
    )
    return Run.model_validate_json(captured_run.model_dump_json())


def _detached_payload(
    installation: Installation, config: Config, intake: FrozenIntake
) -> RuntimePayload:
    integrations = []
    if any(profile["runner"] == "acpx" for profile in config["profiles"].values()):
        integrations.append("acpx")
    if config.get("implement", {}).get("review_launch", "auto") != "disabled":
        integrations.append("ocr")
    return select_runtime_payload(
        installation,
        graph_sha256=intake.graph_sha256,
        policy_sha256=intake.policy_sha256,
        integrations=tuple(integrations),
        include_settings=True,
    )


def installed_payload(installation: Installation, run: Run) -> RuntimePayload | None:
    """Verify the saved approval against the installed generation before using its route."""
    require_installed_run(run)
    approval = run.detached_approval
    if approval is None:
        return None
    assert run.intake is not None
    require(
        launch_generation(installation) == approval.generation,
        "Detached Runtime installation changed since submission",
    )
    require(run.config_path == METHOD_CONFIG, "Use the selected method configuration")
    path = relative(installation.method, "factory.yaml")
    settings = validate_installed_settings(parse_yaml(path.read_bytes()))
    execution = settings["execution"]
    container = execution.get("container")
    require(
        container is not None
        and container["image"] == run.image
        and not container.get("credential_env")
        and container.get("codex_auth_file_env") is None
        and (run.target is None or execution.get("answer_timeout") == run.answer_timeout),
        "Detached Runtime profile changed since submission",
    )
    payload = select_runtime_payload(
        installation,
        graph_sha256=run.intake.graph_sha256,
        policy_sha256=run.intake.policy_sha256,
        integrations=approval.integrations,
        include_settings=True,
    )
    require(payload.sha256 == approval.runtime_sha256, "Detached Runtime payload changed")
    return payload


def _preflight_image(
    root: Path, image: str, target: HostTarget | None, *, expected_endpoint: str | None = None
) -> str | None:
    if target is None:
        from factory.isolated_runs.docker import DockerAdapter

        return DockerAdapter(root).require_detached_image(
            image, expected_endpoint=expected_endpoint
        )
    from factory.isolated_runs.sandbox_qualification import SandboxQualification

    assert target.qualification is not None
    SandboxQualification(root, target, target.qualification).require_installed_image(image)
    return None


def recheck_provider(root: Path, run: Run, config: Config) -> None:
    """Recheck a live request against its original endpoint, never a reselected alias."""
    assert run.intake is not None and run.image is not None
    require_image_workers(run.intake.graph, config, remote=run.target is not None)
    endpoint = run.docker_approval.endpoint if run.docker_approval is not None else None
    _preflight_image(root, run.image, run.target, expected_endpoint=endpoint)


def _image_settings(raw: bytes, *, remote: bool) -> bytes:
    try:
        return detached_runtime_settings(raw)
    except Invalid as exc:
        raise Invalid(installed_route_unavailable(remote)) from exc


def _submit(
    root: Path, path: Path, request: Request, proposed_id: str
) -> tuple[Run, worktree_input.WorktreePreview | None]:
    locations = bound_project_locations(root)
    installed = locations is not None
    relative_config = _config_name(root, path)
    raw_bytes = path.read_bytes()
    raw = parse_yaml(raw_bytes.decode("utf-8"))
    require(isinstance(raw, dict), "Invalid controlling configuration")
    assert isinstance(raw, dict)
    execution = raw.get("execution")
    if isinstance(execution, dict):
        # A temporary invalid run limit blocks admission without discarding the request.
        execution.pop("max_parallel_runs", None)
    settings = validate_installed_settings(raw) if installed else validate_settings(raw)
    cfg = settings["execution"]
    mode = request.mode if request.mode is not None else cfg.get("workspace", "shared")
    require(request.host is None or mode == "container", "Sandbox host requires container mode")
    container = cfg.get("container")
    image = container["image"] if container is not None else None
    credentials = tuple(container.get("credential_env", ())) if container else ()
    auth_file = container.get("codex_auth_file_env") if container else None
    detached = installed and mode == "container"
    execution_settings = None
    if detached:
        require_installed_container(request, image, credentials, auth_file)
        execution_settings = _image_settings(raw_bytes, remote=request.host is not None)
    target = select_host(root, request.host) if request.host is not None else None
    if detached and target is not None:
        require_installed_target(target, image)
    before = git(root, "rev-parse", "--verify", "HEAD")
    verify_owner_git_base(root, before)
    branch = git(root, "branch", "--show-current") or None
    dirty = bool(git(root, "status", "--porcelain", "--untracked-files=normal"))
    if dirty and request.snapshot is None:
        if request.host is not None or mode == "container" or not installed:
            raise Invalid("Isolated runs require a clean checkout for this route")
        raise DirtyCheckout(request.task)
    source = None
    private_generation = None
    if request.snapshot is not None:
        require(
            installed
            and request.mode == "worktree"
            and request.host is None
            and request.predecessor is None
            and request.delivery is None,
            "Private Worktree input cannot use a predecessor, container, remote or delivery",
        )
        assert locations is not None
        require(
            dirty or request.include, "Clean Worktree submissions use the current HEAD directly"
        )
        private_generation = launch_generation(locations.installation)
        source = worktree_input.preview(root, request.include)
        require(not source.blocked, "Resolve blocked Worktree input paths before capture")
        require(
            (source.head, source.branch) == (before, f"refs/heads/{branch}" if branch else None),
            "Original branch or HEAD changed during Worktree preview",
        )
    else:
        require(not request.include, "Supplemental input requires an approved Worktree snapshot")
    registry = Registry(root)
    registry.require_predecessor(request.predecessor)
    registry.require_public_base(before)
    if mode == "shared" and not installed:
        check_shared_checkout(root)
    answer_timeout = cfg.get("answer_timeout") if target is not None else None
    require(
        target is None or answer_timeout is not None, "Set execution.answer_timeout for OpenSandbox"
    )
    require(mode != "container" or image, "Set execution.container.image in the controlling YAML")
    require(
        settings.get("implement", {}).get("pilot_bundle_sha256") is None,
        "This configuration is reserved for a diagnostic pilot",
    )
    require(
        workflow_database_path(root, control=True).is_file(),
        "Unknown graph input for this operation",
    )
    definition = read_graph(path, remote=target is not None)
    config = load_config(path, config_bytes=raw_bytes)
    intake = freeze_run_intake(
        root, config, proposed_id, config_name=relative_config, definition=definition
    )
    require(
        request.accept_local_commit or source is None and not owned_outputs(intake.graph),
        "Writing or private Worktree input requires --accept-local-commit",
    )
    setup = _worktree_setup(config) if installed and mode == "worktree" else ()
    if source is not None:
        assert private_generation is not None
        require(
            _snapshot_digest(source, intake, definition, setup, private_generation)
            == request.snapshot,
            "Worktree preview changed; approve a new snapshot",
        )
    if sys.platform == "darwin" and mode in {"shared", "worktree"}:
        _require_local_check_capabilities(intake)
    if installed and mode in {"worktree", "container"}:
        _require_tree_files(root, before, pinned_checkout_files(root, config, intake))
    overlay = None
    if not installed and not git(root, "ls-files", "--", relative_config):
        require(mode == "container", "Worktree runs require a tracked factory configuration")
        if answer_timeout is not None:
            config = load_config(path, config_bytes=pinned_answer_config(raw_bytes, answer_timeout))
            intake = pin_intake_policy(root, config, intake)
        overlay = overlay_digest(root, config)
    profile_id = config["_project"]["data"]["id"]
    collection = CollectionGrant(
        allowed=export_policy.submitted_collection(raw_bytes), policy_sha256=intake.policy_sha256
    )
    source_paths = set(intake.source_files)
    if installed:
        source_paths.update(
            Path(name).relative_to(root).as_posix() for name in config["_project"]["files"]
        )
    for directory in intake.decomposition_directories:
        source_paths.update(
            member.relative_to(root).as_posix() for member in relative(root, directory).rglob("*")
        )
    for name in sorted(source_paths):
        require(
            bool(git(root, "--literal-pathspecs", "ls-files", "--", name)),
            f"Accepted source must be tracked: {name}",
        )
    check_intake_sources(root, intake, "SOURCE_DRIFT during submission")
    if source is None:
        require(
            not git(root, "status", "--porcelain", "--untracked-files=normal"),
            "Checkout changed during intake",
        )
    require(git(root, "rev-parse", "--verify", "HEAD") == before, "HEAD changed during intake")
    docker_approval = None
    sandbox_approval = None
    if detached:
        assert locations is not None and image is not None and execution_settings is not None
        owner_policy_sha256 = intake.policy_sha256
        execution_config = load_config(path, config_bytes=execution_settings)
        require_image_workers(intake.graph, execution_config, remote=target is not None)
        intake = pin_intake_policy(root, execution_config, intake, detached_runtime=True)
        payload = _detached_payload(locations.installation, config, intake)
        approval = DetachedApproval(
            generation=launch_generation(locations.installation),
            runtime_sha256=payload.sha256,
            owner_policy_sha256=owner_policy_sha256,
            integrations=payload.integrations,
        )
        endpoint = _preflight_image(root, image, target)
        if target is None:
            assert endpoint is not None
            docker_approval = DockerApproval(**approval.model_dump(), endpoint=endpoint)
        else:
            sandbox_approval = approval
    if target is not None:
        require(
            not control_key_names(root).intersection((*credentials, auth_file)),
            "Sandbox control credentials cannot be supplied to the project profile",
        )
        require(
            not credentials and auth_file is None,
            "OpenSandbox Runtime requires server-qualified credentials without transfer",
        )
    recipient = (
        remote_destination(root, request.delivery.remote).recipient
        if isinstance(request.delivery, PullRequestDelivery)
        else None
    )
    created_at = time.time()
    run = Run(
        id="run-" + uuid.uuid4().hex[:12],
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode("utf-8")),
        intake=intake,
        config_path=relative_config,
        profile_id=profile_id,
        collection=collection,
        mode=mode,
        target=target,
        pr_recipient=recipient,
        image=image if mode == "container" else None,
        docker_approval=docker_approval,
        sandbox_approval=sandbox_approval,
        credential_names=credentials,
        codex_auth_file_env=auth_file,
        overlay_sha256=overlay,
        answer_timeout=answer_timeout,
        base=Base(commit=before, branch=branch) if request.predecessor is None else None,
        source_branch=branch,
        original_head=before,
        private_generation=private_generation,
        worktree_setup=setup,
        predecessor=request.predecessor,
        stage=graph(definition, remote=target is not None).entry,
        created_at=created_at,
        reason="Awaiting installed Control host" if installed else "Awaiting admission",
        wait_reason="admission",
        waits=(WaitSpan(reason="admission", began_at=created_at),),
    )
    return run, source


def _require_local_check_capabilities(intake: FrozenIntake) -> None:
    """Reject the full Factory checker in the macOS project-command sandbox."""
    for task in intake.graph["tasks"].values():
        for check in task["required_checks"]:
            if check["kind"] == "observation":
                continue
            execution = check["execution"]
            if execution.get("runner") == "factory-check":
                raise Invalid(
                    f"CHECK_CAPABILITY_UNAVAILABLE: {check['id']} in {execution['cwd']} "
                    "runs the full Factory checker, which requires loopback sockets "
                    "and process signals. "
                    "The macOS project-command sandbox denies these operations. "
                    "This required check needs a qualified execution environment."
                )


def submit(
    root: Path,
    config: str | None,
    request: Request,
    *,
    registration: Callable[[], AbstractContextManager[None]] | None = None,
) -> Run:
    require_owner(root)
    require_submit_operator(root)
    require(request.key.strip() and request.task.strip(), "Request key and task must not be blank")
    proposed_id = proposal_id(request.task)
    require(
        proposed_id is not None,
        "SOURCE_QUALIFICATION_REQUIRED: qualify the original request in Implement and submit "
        "its proposal ID. Ask the owner about missing requirements or use Planning.",
    )
    assert proposed_id is not None
    path = config_location(root, config)
    locations = bound_project_locations(root)
    require(
        locations is None or registration is not None,
        "Installed submission requires a ready Control host",
    )
    config_path = _config_name(root, path)
    registry = Registry(root)

    def retry(existing: Run) -> None:
        active = locations is not None and existing.finished_at is None
        if active:
            assert locations is not None
            installed_payload(locations.installation, existing)
        if existing.private_input is None:
            _check_intake_retry(root, path, existing)
        if active and existing.detached_approval is not None:
            config = load_config(path, config_bytes=run_config_bytes(path, existing))
            recheck_provider(root, existing, config)

    already = registry.existing(request, config_path)
    if already is not None:
        retry(already)
        if registration is not None and already.finished_at is None:
            with registration():
                return already
        return already
    prepared, source = _submit(root, path, request, proposed_id)

    def checked() -> Run:
        assert prepared.intake is not None
        if locations is not None:
            installed_payload(locations.installation, prepared)
        config_bytes = None
        if prepared.overlay_sha256 or prepared.detached_approval is not None:
            config_bytes = run_config_bytes(path, prepared)
        if (approval := prepared.detached_approval) is not None:
            load_run_intake(
                root,
                config_path,
                prepared.intake.model_copy(update={"policy_sha256": approval.owner_policy_sha256}),
            )
        load_run_intake(
            root,
            config_path,
            prepared.intake,
            config_bytes=config_bytes,
            detached_runtime=prepared.detached_approval is not None,
        )
        require(
            read_graph(path, remote=prepared.target is not None) == prepared.definition,
            "Control definition changed during submission",
        )
        if source is not None:
            config_snapshot = load_config(path)
            assert locations is not None
            generation = launch_generation(locations.installation)
            require(generation == prepared.private_generation, "Factory installation changed")
            require(
                _snapshot_digest(
                    source,
                    prepared.intake,
                    prepared.definition,
                    _worktree_setup(config_snapshot),
                    generation,
                )
                == request.snapshot,
                "Worktree approval changed before registration",
            )
            return _capture_private(root, prepared, source)
        require(
            not git(root, "status", "--porcelain", "--untracked-files=normal"),
            "Checkout changed before registration",
        )
        require(
            git(root, "rev-parse", "--verify", "HEAD") == prepared.original_head
            and (git(root, "branch", "--show-current") or None) == prepared.source_branch,
            "HEAD or branch changed before registration",
        )
        return prepared

    with reservation(root):
        if bound_project_locations(root) is not None:
            prepare_bound_storage(root, provision=True)
        with registration() if registration is not None else nullcontext():
            accepted = registry.submit(request, config_path, checked)
    if accepted.id != prepared.id:
        retry(accepted)
    return accepted


def _check_intake_retry(root: Path, path: Path, run: Run) -> None:
    require(run.intake is not None, "Stored request has no qualified Implement source")
    assert run.intake is not None
    config_bytes = (
        run_config_bytes(path, run)
        if run.overlay_sha256 is not None or run.detached_approval is not None
        else None
    )
    with read_only():
        if (approval := run.detached_approval) is not None:
            check_intake_retry(
                root,
                run.config_path,
                run.intake.model_copy(update={"policy_sha256": approval.owner_policy_sha256}),
            )
        check_intake_retry(
            root,
            run.config_path,
            run.intake,
            config_bytes=config_bytes,
            detached_runtime=run.detached_approval is not None,
        )
    require(
        read_graph(path, remote=run.target is not None) == run.definition,
        "Request key already belongs to different inputs",
    )
