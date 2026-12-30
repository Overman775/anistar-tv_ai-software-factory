"""Runner-side receiver preparation."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from factory.checks import factory_check
from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs import receiver_read
from factory.isolated_runs.binding import (
    Binding,
    binding_config,
    read_binding,
    require_installed_local_mode,
)
from factory.isolated_runs.binding import (
    validate_review_route as validate_review_route,
)
from factory.isolated_runs.binding import (
    validate_supervised_routes as validate_supervised_routes,
)
from factory.isolated_runs.contracts import (
    Mode,
    owned_outputs,
)
from factory.isolated_runs.docker import SCRATCH
from factory.isolated_runs.project import (
    check_shared_checkout,
    overlay_digest,
    prepare_bound_storage,
)
from factory.isolated_runs.service import (
    installed_launch_environment,
    installed_native_path,
    protected_directory,
)
from factory.ocr import resolve_ocr
from factory.project.contracts import ProjectData
from factory.project.profile_io import bound_project_locations
from factory.project.profile_rules import project_checks
from factory.runtime.contracts import (
    Config,
    Graph,
    GraphTopology,
    LockedGraph,
    agent_key,
)
from factory.runtime.final_review import settings as final_review_settings
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import (
    check_config,
    load_config,
)
from factory.runtime.workflow_core import (
    Invalid,
    digest,
    lock,
    relative,
    require,
)


def pilot_owned_file(root: Path, name: str) -> tuple[Path, os.stat_result]:
    path = relative(root, name)
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1,
        "Pilot output is not a Runtime-owned regular file",
    )
    for parent in (path.parent, *path.parent.parents):
        if not parent.is_relative_to(root):
            break
        parent_info = parent.stat()
        require(
            parent_info.st_uid == os.geteuid() and not parent_info.st_mode & 0o022,
            "Pilot output parent is writable by the worker",
        )
        if parent == root:
            break
    return path, info


def require_installed_runtime_qualification(
    root: Path,
    mode: Mode,
    graph: GraphTopology,
    config: Config,
    *,
    remote: bool = False,
    probe_direct: bool = True,
) -> None:
    from factory.isolated_runs.macos_worker import check_codex_login, validate_native_local_routes

    require_installed_local_mode(mode, remote=remote)
    search_path = installed_native_path(root)
    executable = validate_native_local_routes(
        graph, config, search_path=search_path, probe_direct=probe_direct
    )
    if executable is not None:
        check_codex_login(executable, root, path=search_path)


def check_local_readiness(
    root: Path, graph: GraphTopology, config: Config, *, verify_version: bool = False
) -> None:
    """Check the adapter needed by the currently runnable model assignments."""
    from factory.adapters.acpx_adapter import client_executable, connection_directory, executable
    from factory.integrations.acpx import check as check_acpx
    from factory.integrations.contracts import load_card
    from factory.integrations.files import shared_component_definition, shared_component_directory
    from factory.isolated_runs.macos_worker import check_codex_login, codex_executable

    locations = bound_project_locations(root)
    assert locations is not None
    profiles = {
        graph["agents"][agent_key(node)]["profile"]
        for node in graph["nodes"]
        if not node["depends_on"] and node["agent"] is not None
    }
    search_path = installed_launch_environment(root)["PATH"]
    for name in sorted(profiles):
        profile = config["profiles"][name]
        component = profile["harness"]
        try:
            if profile["runner"] == "acpx":
                component = "ACPX"
                method = Path(config["_path"]).parent
                client_executable(config["acpx"]["command"], method)
                backend = config["acpx"]["connections"][profile["connection"]]["command"]
                if "/" in backend or "\\" in backend:
                    executable(backend, connection_directory(method, root))
                else:
                    require(
                        shutil.which(backend, path=search_path),
                        f"Executable unavailable on PATH: {backend}",
                    )
                if verify_version:
                    definition = shared_component_definition(locations.installation, "acpx")
                    installed = (
                        shared_component_directory(locations.installation, "acpx") / "installed"
                    )
                    check_acpx(root, load_card(definition / "integration.yaml"), installed)
            elif profile["runner"] == "pydantic":
                from factory.isolated_runs.macos_worker import check_direct_providers
                from factory.isolated_runs.pydantic_worker.policy import validate_profile

                route = validate_profile(profile, config["models"][profile["model"]])
                if verify_version:
                    check_direct_providers({route.provider}, search_path=search_path)
                else:
                    require(shutil.which("codex", path=search_path), "Codex sandbox unavailable")
            elif verify_version and component == "codex" and sys.platform in {"darwin", "linux"}:
                check_codex_login(codex_executable(path=search_path), root, path=search_path)
            else:
                require(shutil.which(component, path=search_path), "Executable unavailable on PATH")
        except (OSError, ValueError) as exc:
            raise Invalid(
                f"{name}: {component} unavailable. Repair the selected client. {exc}"
            ) from None


def _available_executable(command: str, cwd: Path) -> str | None:
    if os.path.dirname(command):
        return shutil.which(str(cwd / command))
    search_path = os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path())
    return shutil.which(command, path=search_path)


def _project_test_executables(root: Path, policy: ProjectData) -> None:
    checks = project_checks(policy, all_processes=False)
    commands = {
        check["id"]: check["execution"] for check in checks if check["kind"] != "observation"
    }
    required = {
        stage
        for check in checks
        if check["kind"] == "tests"
        for stage in check["execution"].get("stages", [check["id"]])
    }
    for check_id in sorted(required):
        require(check_id in commands, f"Missing project test command for check {check_id}")
        execution = commands[check_id]
        cwd = root if execution["cwd"] == "." else relative(root, execution["cwd"])
        require(cwd.is_dir(), f"Project test working directory unavailable for check {check_id}")
        require(
            execution["argv"] and _available_executable(execution["argv"][0], cwd),
            f"Project test executable unavailable for check {check_id}",
        )


def _remote_worker_executables(config: Config, root: Path) -> None:
    defaults = set(config["_defaults"].values())
    profiles = [config["profiles"][profile_id] for profile_id in sorted(defaults)]
    for profile in profiles:
        if profile["runner"] == "native" and profile["harness"] != "codex":
            tool = profile["harness"]
            require(shutil.which(tool), f"Missing native worker executable: {tool}")
    if any(profile["runner"] == "acpx" for profile in profiles):
        from factory.adapters.acpx_adapter import executable
        from factory.integrations.acpx import CLIENT_COMMAND

        command = config["acpx"]["command"]
        if command == CLIENT_COMMAND:
            executable(command, Path(config["_path"]).parent)
        else:
            require(_available_executable(command, root), "ACP client executable unavailable")


def _prepare_factory_checks(root: Path, policy: ProjectData, *, isolated: bool) -> None:
    directories = {
        check["execution"]["cwd"]
        for check in project_checks(policy)
        if check["kind"] != "observation" and check["execution"].get("runner") == "factory-check"
    }
    for name in sorted(directories):
        directory = root if name == "." else relative(root, name)
        require((directory / "Makefile").is_file(), f"Factory check Makefile unavailable: {name}")
        if not isolated:
            environment = directory / factory_check.DEVELOPMENT_ENVIRONMENT
            require(
                (environment / ".factory-ready.json").is_file(),
                f"No prepared development environment in {name}; Local cannot run project setup "
                "with write access to the accepted checkout",
            )
            continue
        setup = subprocess.run(
            [factory_check.make_executable(), "setup-dev"],
            cwd=directory,
            env={**factory_check.make_environment(), "FACTORY_SETUP_PYTHON": sys.executable},
            capture_output=True,
            text=True,
            check=False,
        )
        require(
            setup.returncode == 0,
            f"Factory check development environment preparation failed in {name}: "
            + (setup.stderr or setup.stdout or "").strip(),
        )


def _install_worktree_integration(root: Path, integration: str) -> None:
    installation = subprocess.run(
        [".factory/tooling/bin/cli", "integrations", "install", integration, "--json"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    require(
        installation.returncode == 0,
        f"Worktree {integration.upper()} preparation failed: "
        + (installation.stderr or installation.stdout).strip(),
    )


def preflight(
    config: Path,
    expected_overlay: str | None,
    *,
    prepare_worktree: bool = False,
    remote: bool = False,
    managed: bool = False,
) -> None:
    cfg = load_config(config)
    if expected_overlay is not None:
        require(
            expected_overlay == overlay_digest(Path.cwd().resolve(), cfg),
            "Container does not have the pinned factory installation",
        )
    pilot = cfg.get("implement", {}).get("pilot_bundle_sha256") is not None
    root = Path.cwd().resolve()
    if managed:
        from factory.adapters.acpx_adapter import executable
        from factory.isolated_runs.linux_supervisor import docker_configuration

        supervisor = docker_configuration({})
        directory = config.resolve().parent
        client = Path(executable(cfg["acpx"]["command"], directory))
        qualified_connection = cfg["acpx"]["connections"].get(supervisor.connection)
        require(
            digest(client.read_bytes()) == supervisor.acpx_sha256
            and qualified_connection is not None,
            "Installed ACPX does not match the qualified Docker profile",
        )
        assert qualified_connection is not None
        require(
            [
                executable(qualified_connection["command"], directory),
                *qualified_connection.get("args", []),
            ]
            == supervisor.backend_argv(),
            "Selected ACPX connection differs from the protected Docker profile",
        )
        binding = read_binding(Path(SCRATCH))
        require(
            binding.mode == "container"
            and binding.intake is not None
            and binding.worker_scope is not None
            and Path(binding.workspace) == root
            and root / binding.config_path == config.resolve()
            and binding_rules.programmatic(binding),
            "Docker preflight differs from the bound Runtime intake",
        )
        assert binding.intake is not None
        bound_graph = load_run_intake(root, binding.config_path, binding.intake)
        validate_supervised_routes(
            bound_graph, cfg, (supervisor.connection, supervisor.model, supervisor.effort)
        )
    require(not prepare_worktree, "Checkout-local setup has no qualified command boundary")
    _prepare_factory_checks(root, cfg["_project"]["data"], isolated=remote or managed)
    if remote:
        _remote_worker_executables(cfg, root)
        _project_test_executables(root, cfg["_project"]["data"])
    review = final_review_settings(root, cfg)
    if review is not None and review["launch"] == "auto":
        resolve_ocr(root)
    if not pilot and not managed:
        login = subprocess.run(
            ["codex", "login", "status"], capture_output=True, text=True, check=False
        )
        require(login.returncode == 0, "Codex login is unavailable in the selected workspace")
    for profile_id in set(cfg["_defaults"].values()):
        profile = cfg["profiles"][profile_id]
        if profile["runner"] == "acpx":
            connection = profile["connection"]
            tool = cfg["acpx"]["connections"][connection]["command"]
            require(shutil.which(tool), f"Missing ACP connection executable: {tool}")


def _remote_environment(directory: Path) -> dict[str, str]:
    try:
        credentials = TypeAdapter(dict[str, str]).validate_json(
            (directory / "model-env.json").read_bytes(), strict=True
        )
    except OSError, ValidationError:
        raise ValueError("Remote model credentials are unavailable or invalid") from None
    require(credentials.get("OPENAI_API_KEY"), "Remote Codex requires an approved API key")
    return {**os.environ, **credentials, "CODEX_HOME": str(directory / "codex-home")}


def remote_preflight(directory: Path) -> None:
    binding = read_binding(directory)
    require(binding.resource_id is not None, "Remote receiver requires a resource binding")
    if binding.worker_scope is not None:
        require(binding.opensandbox, "Wrong Runtime preparation route for OpenSandbox")
        if binding.opensandbox_runtime_sha256 is not None:
            prepare_detached_container(binding)
        else:
            prepare_opensandbox(directory, binding)
        return
    environment = _remote_environment(directory)
    (directory / "codex-home").mkdir(mode=0o700, exist_ok=True)
    login = subprocess.run(
        ["codex", "-c", 'cli_auth_credentials_store="file"', "login", "--with-api-key"],
        input=environment["OPENAI_API_KEY"],
        env=environment,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    require(login.returncode == 0, "Remote Codex could not initialize the approved login")
    os.environ.update(environment)
    preflight(Path(binding.config_path), binding.overlay_sha256, remote=True)


def _pilot_supervisor(
    root: Path, pilot_environment: dict[str, str], *, shared: bool
) -> tuple[Path, int, dict[str, object]] | None:
    supervisor_path = pilot_environment.get("FACTORY_LINUX_SUPERVISOR_SOCKET")
    supervisor_uid_text = pilot_environment.get("FACTORY_LINUX_SUPERVISOR_UID")
    if supervisor_path or supervisor_uid_text:
        from factory.isolated_runs.linux_supervisor import supervisor_request

        require(
            sys.platform == "linux" and supervisor_path and supervisor_uid_text,
            "Linux pilot supervisor configuration is incomplete",
        )
        assert supervisor_path is not None and supervisor_uid_text is not None
        supervisor_uid = int(supervisor_uid_text)
        hello = supervisor_request(Path(supervisor_path), supervisor_uid, {"action": "hello"})
        require(
            isinstance(hello, dict)
            and isinstance(hello.get("worker_uid"), int)
            and isinstance(hello.get("worker_gid"), int)
            and isinstance(hello.get("report_socket"), str)
            and hello.get("connection") in ("opencode", "codex-pilot", "image-acp")
            and type(hello.get("factory_tool_enabled")) is bool
            and (
                not hello["factory_tool_enabled"]
                or hello.get("connection") in ("codex-pilot", "image-acp")
            )
            and isinstance(hello.get("model"), str)
            and isinstance(hello.get("effort"), str)
            and hello.get("shared_checkout") == (str(root) if shared else None),
            "Linux pilot supervisor identity is invalid",
        )
        assert isinstance(hello, dict)
        return Path(supervisor_path), supervisor_uid, hello
    return None


def sandbox_supervisor(directory: Path, binding: Binding) -> tuple[Path, int, dict[str, object]]:
    scope = binding.worker_scope
    require(
        binding.opensandbox
        and binding.mode == "container"
        and scope is not None
        and (scope.address.run_id, scope.resource_id, scope.start_attempt_id)
        == (binding.run_id, binding.resource_id, binding.start_attempt_id)
        and binding_rules.programmatic(binding),
        "OpenSandbox requires a scoped programmatic Runtime",
    )
    assert scope is not None
    try:
        supervisor = _pilot_supervisor(
            Path(binding.workspace),
            binding_rules.bound_environment(directory, binding),
            shared=False,
        )
    except OSError as exc:
        raise Invalid("OpenSandbox worker supervisor is unavailable") from exc
    require(
        supervisor is not None
        and supervisor[2].get("worker_scope") == scope.model_dump(mode="json"),
        "OpenSandbox worker supervisor is not qualified for the bound resource and start",
    )
    assert supervisor is not None
    return supervisor


def bound_pilot_supervisor(
    directory: Path, binding: Binding, environment: dict[str, str]
) -> tuple[Path, int, dict[str, object]]:
    if binding.opensandbox:
        return sandbox_supervisor(directory, binding)
    supervisor = _pilot_supervisor(
        Path(binding.workspace), environment, shared=binding.mode == "shared"
    )
    require(
        supervisor is not None
        and (
            binding.mode != "container"
            or (
                binding.worker_scope is not None
                and supervisor[2].get("docker_scope")
                == binding.worker_scope.model_dump(mode="json")
            )
        ),
        "Worker supervisor differs from the original Runtime binding",
    )
    assert supervisor is not None
    return supervisor


def qualify_pilot_supervisor(
    ledger: Ledger,
    pilot_environment: dict[str, str],
    *,
    shared: bool = False,
    sandbox: tuple[Path, int, dict[str, object]] | None = None,
) -> tuple[Path, int, dict[str, object]] | None:
    supervisor = sandbox or _pilot_supervisor(ledger.root, pilot_environment, shared=shared)
    if supervisor is not None:
        _, _, hello = supervisor
        with ledger.locked():
            registry, registry_info = pilot_owned_file(ledger.root, ".acpxrc.json")
            os.chown(registry, -1, int(str(hello["worker_gid"])))
            os.chmod(registry, (stat.S_IMODE(registry_info.st_mode) & 0o700) | 0o040)
    return supervisor


def prepare_shared(directory: Path) -> None:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    require(
        binding.mode == "shared"
        and binding.intake is not None
        and binding_rules.programmatic(binding)
        and root == Path.cwd().resolve(),
        "Shared Runtime preparation differs from the bound checkout",
    )
    assert binding.intake is not None
    check_shared_checkout(root, provision=binding.local_generation is not None)
    if binding.local_generation is not None:
        graph, config = installed_candidate(root, binding)
        require_installed_runtime_qualification(
            root, binding.mode, graph, config, remote=binding.opensandbox
        )
        return
    supervisor = _pilot_supervisor(
        root, binding_rules.bound_environment(directory, binding), shared=True
    )
    if supervisor is None and binding.native_local:
        from factory.isolated_runs.macos_worker import validate_binding_checkout

        validate_binding_checkout(root, binding)
        return
    require(supervisor is not None, "Shared Runtime requires its protected Linux supervisor")
    assert supervisor is not None
    _prepare_supervised_checkout(root, binding, supervisor[2], "Shared")


def prepare_managed_worktree(directory: Path) -> None:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    require(
        binding.mode == "worktree"
        and binding.intake is not None
        and binding_rules.programmatic(binding)
        and root == Path.cwd().resolve(),
        "Managed Worktree preparation differs from the bound checkout",
    )
    if binding.local_generation is not None:
        prepare_bound_storage(root, provision=True)
        graph, config = installed_candidate(root, binding)
        require_installed_runtime_qualification(
            root, binding.mode, graph, config, remote=binding.opensandbox
        )
        return
    supervisor = _pilot_supervisor(
        root, binding_rules.bound_environment(directory, binding), shared=False
    )
    if supervisor is None and binding.native_local:
        from factory.isolated_runs.macos_worker import validate_binding_checkout

        _prepare_worktree_storage(root)
        validate_binding_checkout(root, binding)
        return
    require(supervisor is not None, "Managed Worktree requires its protected Linux supervisor")
    assert supervisor is not None
    _prepare_worktree_storage(root)
    _prepare_supervised_checkout(root, binding, supervisor[2], "Managed Worktree", provision=True)


def _prepare_worktree_storage(root: Path, *, environment: str = "Managed Worktree") -> None:
    owner = os.geteuid()

    def require_owned(path: Path, info: os.stat_result) -> None:
        require(
            stat.S_ISDIR(info.st_mode) and info.st_uid == owner and not info.st_mode & 0o022,
            f"{environment} requires an operator-owned protected directory {path.relative_to(root)}",
        )

    factory = root / ".factory"
    for path in (root, factory):
        require_owned(path, path.lstat())
    for name in ("memory", "diagnostics"):
        path = factory / name
        if not os.path.lexists(path):
            path.mkdir(mode=0o700)
        require_owned(path, path.lstat())
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require_owned(path, os.fstat(directory))
            os.fchmod(directory, 0o700)
        finally:
            os.close(directory)


def prepare_opensandbox(directory: Path, binding: Binding) -> None:
    root = Path(binding.workspace)
    require(
        root == Path.cwd().resolve() and binding.intake is not None,
        "OpenSandbox preparation differs from the bound checkout",
    )
    require(
        not (directory / "model-env.json").exists(),
        "OpenSandbox Runtime forbids credential transfer",
    )
    if binding.sandbox_worker_groups:
        _prepare_worktree_storage(root, environment="OpenSandbox")
        start_docker_supervisor(directory, binding)
    _prepare_supervised_checkout(
        root, binding, sandbox_supervisor(directory, binding)[2], "OpenSandbox"
    )


def _prepare_detached_acp_registry(root: Path, config: Config) -> None:
    from factory.adapters.acpx_adapter import install_connection
    from factory.isolated_runs.project import git

    name, alias = ".acpxrc.json", "image-acp"
    plan = install_connection(config, root, alias, dry_run=True)
    if git(root, "ls-files", "--", name):
        require(
            not plan["would_write"],
            "Approved tracked Docker ACP registry differs from image profile",
        )
        return
    registry = relative(root, name)
    install_connection(config, root, alias)
    info = registry.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022
        and json.loads(registry.read_bytes()) == {"agents": {alias: {"argv": plan["argv"]}}},
        "Detached Docker requires its own protected generated ACP registry",
    )
    parent = relative(root, ".git/info")
    parent.mkdir(mode=0o700, exist_ok=True)
    protected_directory(parent, os.geteuid())
    with lock(parent / "overfactory-acpx.lock", wait=True):
        exclude = relative(parent, "exclude")
        previous = exclude.read_bytes() if exclude.is_file() else b""
        rule = b"/.acpxrc.json"
        if rule not in previous.splitlines():
            with tempfile.NamedTemporaryFile(dir=parent, delete=False) as stream:
                target = Path(stream.name)
                try:
                    stream.write(previous.rstrip(b"\n") + b"\n" + rule + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                    target.replace(exclude)
                finally:
                    target.unlink(missing_ok=True)


def _require_detached_output_files(root: Path, base: str, scope: frozenset[str]) -> None:
    from factory.isolated_runs.project import git

    for name in sorted(scope):
        entry = git(root, "--literal-pathspecs", "ls-tree", "--full-tree", "-z", base, "--", name)
        metadata, _, path = entry.partition("\t")
        fields = metadata.split()
        require(
            len(fields) == 3
            and fields[0] in {"100644", "100755"}
            and fields[1] == "blob"
            and path == name + "\0",
            f"Docker owns must name an existing tracked file in the approved base: {name}",
        )
        try:
            _, info = pilot_owned_file(root, name)
        except (OSError, ValueError) as exc:
            raise Invalid(f"Docker owned file is unavailable: {name}: {exc}") from None
        require(
            bool(info.st_mode & stat.S_IXUSR) == (fields[0] == "100755")
            and git(root, "hash-object", "--no-filters", "--", name) == fields[2],
            f"Docker owned file differs from the approved base: {name}",
        )


def prepare_detached_container(binding: Binding) -> None:
    from factory.adapters.acpx_adapter import executable
    from factory.isolated_runs.linux_supervisor import DOCKER_WORKER_ID, docker_configuration

    root = Path(binding.workspace)
    scope, intake = binding.worker_scope, binding.intake
    base = binding.base_sha
    assert scope is not None and intake is not None and base is not None
    config_path = binding_config(binding)
    graph = load_run_intake(root, binding.config_path, intake)
    config = load_config(config_path)
    require(
        "image-acp" in config.get("acpx", {}).get("connections", {}),
        "Docker ACP profile unavailable",
    )
    outputs = owned_outputs(intake.graph)
    require(".acpxrc.json" not in outputs, "Docker ACP registry is not an owned output")
    _require_detached_output_files(root, base, outputs)
    _prepare_detached_acp_registry(root, config)
    qualified = docker_configuration(
        scope.model_dump(mode="json"),
        sandbox_worker_groups=binding.sandbox_worker_groups,
        detached=True,
    )
    validate_supervised_routes(
        graph, config, (qualified.connection, qualified.model, qualified.effort)
    )
    require(
        executable(config["acpx"]["command"], config_path.parent) == qualified.acpx,
        "Installed ACPX differs from the approved Docker image profile",
    )
    policy = config["_project"]["data"]
    _project_test_executables(root, policy)
    _prepare_factory_checks(root, policy, isolated=False)
    review = final_review_settings(root, config)
    if review is not None and review["launch"] == "auto":
        resolve_ocr(root)
    if binding.opensandbox:
        from factory.paths import DOCKER_REVIEW_TOOLS

        staging = Path(DOCKER_REVIEW_TOOLS)
        protected_directory(staging.parent, os.geteuid())
        try:
            staging.mkdir(mode=0o700)
        except FileExistsError:
            protected_directory(staging, os.geteuid())
        handle = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchown(handle, -1, DOCKER_WORKER_ID)
            os.fchmod(handle, 0o710)
        finally:
            os.close(handle)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        require(
            info.st_uid == os.geteuid() and not info.st_mode & 0o022,
            "Docker checkout directory is not controller-owned",
        )
        os.fchown(directory, -1, DOCKER_WORKER_ID)
        os.fchmod(directory, 0o750)
    finally:
        os.close(directory)


def _prepare_supervised_checkout(
    root: Path,
    binding: Binding,
    hello: dict[str, object],
    environment: str,
    *,
    provision: bool = False,
) -> None:
    from factory.adapters.acpx_adapter import executable, install_connection
    from factory.integrations.acpx import CLIENT_COMMAND

    assert binding.intake is not None
    config = load_config(root / binding.config_path)
    config_directory = (root / binding.config_path).parent
    require(bool(config.get("acpx")), f"{environment} Runtime needs a registered ACPX client")
    if binding.overlay_sha256 is not None:
        require(
            overlay_digest(root, config) == binding.overlay_sha256,
            f"{environment} Runtime differs from the pinned factory installation",
        )
    graph = load_run_intake(root, binding.config_path, binding.intake)
    validate_supervised_routes(
        graph,
        config,
        (hello["connection"], hello["model"], hello["effort"]),
        environment=environment,
    )
    if provision:
        if config["acpx"]["command"] == CLIENT_COMMAND:
            _install_worktree_integration(root, "acpx")
        install_connection(config, root, str(hello["connection"]))
    client = Path(executable(config["acpx"]["command"], config_directory))
    connection = config["acpx"]["connections"].get(str(hello["connection"]))
    require(
        connection is not None
        and digest(client.read_bytes()) == hello.get("acpx_sha256")
        and digest((root / ".acpxrc.json").read_bytes()) == hello.get("registry_sha256"),
        f"{environment} checkout ACPX client or registry differs from the protected profile",
    )
    assert connection is not None
    require(
        [executable(connection["command"], config_directory), *connection.get("args", [])]
        == hello.get("backend_argv"),
        f"{environment} checkout backend differs from the protected profile",
    )
    _prepare_factory_checks(root, config["_project"]["data"], isolated=binding.mode == "container")
    review = final_review_settings(root, config)
    if review is not None and review["launch"] == "auto":
        if provision:
            _install_worktree_integration(root, "ocr")
        resolve_ocr(root)


def start_docker_supervisor(directory: Path, binding: Binding) -> None:
    from factory.isolated_runs.linux_supervisor import (
        _DOCKER_SUPERVISOR_SOCKET,
        _SANDBOX_GROUPS_SOCKET,
        _docker_group_request,
        supervisor_request,
    )

    scope = binding.worker_scope
    require(scope is not None, "Docker supervisor requires a binding")
    assert scope is not None
    sandbox = binding.sandbox_worker_groups
    require(sandbox == binding.opensandbox, "Container worker group route differs from its binding")
    scope_field = "worker_scope" if sandbox else "docker_scope"
    if _DOCKER_SUPERVISOR_SOCKET.is_socket():
        response = supervisor_request(_DOCKER_SUPERVISOR_SOCKET, 0, {"action": "hello"})
        require(
            isinstance(response, dict)
            and response.get(scope_field) == scope.model_dump(mode="json"),
            "Docker worker supervisor belongs to another run",
        )
        return
    if sandbox:
        from factory.adapters.acpx_adapter import install_connection

        require(
            _docker_group_request(
                scope.model_dump(mode="json"), "hello", socket_path=_SANDBOX_GROUPS_SOCKET
            )
            == {"ready": True},
            "OpenSandbox host worker groups are not qualified for this start",
        )
        if binding.opensandbox_runtime_sha256 is None:
            root = Path(binding.workspace)
            config = load_config(root / binding.config_path)
            require(
                "codex-pilot" in config.get("acpx", {}).get("connections", {}),
                "OpenSandbox needs the protected Codex connection in the pinned profile",
            )
            install_connection(config, root, "codex-pilot")
    source = Path(__file__).with_name("linux_supervisor.py")
    action = "--opensandbox-supervisor" if sandbox else "--docker-supervisor"
    if binding.detached_runtime_sha256 is not None:
        action = "--detached-opensandbox-supervisor" if sandbox else "--detached-supervisor"
    with (directory / "supervisor.stderr").open("ab") as errors:
        child = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(source),
                action,
                scope.model_dump_json(),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            start_new_session=True,
        )
    deadline = time.monotonic() + 30
    while not _DOCKER_SUPERVISOR_SOCKET.is_socket():
        require(child.poll() is None, "Docker worker supervisor exited before readiness")
        require(time.monotonic() < deadline, "Docker worker supervisor readiness is unknown")
        time.sleep(0.1)
    response = supervisor_request(_DOCKER_SUPERVISOR_SOCKET, 0, {"action": "hello"})
    require(
        isinstance(response, dict)
        and response.get("worker_uid") == 1001
        and response.get(scope_field) == scope.model_dump(mode="json"),
        "Wrong Docker worker identity",
    )


def installed_candidate(root: Path, binding: Binding) -> tuple[Graph | LockedGraph, Config]:
    path = binding_config(binding)
    state = receiver_read.journal(root, binding)
    if state is not None:
        receiver_read.validate_pilot_journal(state, binding)
        require(state["config"]["_path"] == str(path), "Runtime configuration binding changed")
        check_config(state)
        return state["graph"], state["config"]
    require(binding.intake is not None, "Installed receiver requires qualified run intake")
    assert binding.intake is not None
    graph = load_run_intake(root, binding.config_path, binding.intake)
    return graph, load_config(path)


def parallel_local_worktree(root: Path, binding: Binding) -> bool:
    if not binding.native_local or binding.mode != "worktree" or binding.local_generation is None:
        return False
    from factory.database.sqlite.isolated_run_registry import Registry

    run = Registry(root).get(binding.run_id)
    return run.mode == "worktree" and run.copy_grant is not None
