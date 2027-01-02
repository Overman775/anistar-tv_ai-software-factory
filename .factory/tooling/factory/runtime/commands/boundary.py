"""Run project commands under the platform policy for personal Local."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from hashlib import file_digest
from pathlib import Path
from shutil import which
from typing import TYPE_CHECKING, BinaryIO, TypedDict

from factory.runtime.commands.process import Process, ProcessResult, run_process, start_process
from factory.runtime.commands.workspace import (
    CheckWorkspace,
    PrivateWorkspace,
    WorktreeCopy,
    home_identity,
    needs_worktree_copy,
)

if TYPE_CHECKING:
    from factory.checks.command import CommandSandbox, SandboxPolicy
    from factory.locations import ProjectLocations


SANDBOX = Path("/usr/bin/sandbox-exec")
_MACOS_POLICY = (
    "(version 1)",
    "(allow default)",
    "(deny file-write* network* signal sysctl-write process-info-setcontrol)",
    "(deny appleevent-send mach-lookup mach-register mach-priv-task-port iokit-open)",
    # Darwin's uname uses these selectors. Seatbelt can classify its
    # lookup as sysctl-write, including when Python imports ctypes.
    # Go's Darwin numeric page-size lookup is classified as hw.pagesize_compat.
    '(allow sysctl-write (sysctl-name "kern.ostype" "kern.osrelease" '
    '"kern.version" "kern.hostname" "hw.machine" "hw.pagesize_compat"))',
    '(allow file-write* (literal "/dev/null") (subpath (param "SCRATCH")))',
)
_WRITE_RULE = '(allow file-write* (subpath (param "{}")))'
_PARENT_RULE = '(allow file-write-data (literal (param "{}")))'
_OUTPUT_RULE = '(allow file-write* (literal (param "{}")))'
_PROTECTED_RULE = '(deny file-read-data file-write* (subpath (param "{}")))'
_TOOL_RULES = (
    '(allow sysctl-write (sysctl-name "kern.argmax"))',  # sysconf(_SC_ARG_MAX), e.g. xargs
    "(allow signal (target same-sandbox))",
)
_LOCAL_SERVICES = (
    '(allow network-bind network-inbound (local tcp "localhost:*"))',
    '(allow network-outbound (remote tcp "localhost:*"))',
)
_LOCAL_UDP = (
    '(allow network-bind network-inbound (local udp "localhost:*"))',
    '(allow network-outbound (remote udp "localhost:*"))',
)


_SYSTEM_INFO = {
    "cpu_count": '(allow sysctl-read (sysctl-name "hw.ncpu"))',
    "cpu_brand": '(allow sysctl-read (sysctl-name "machdep.cpu.brand_string"))',
    # Darwin getifaddrs during local cache lock initialization.
    "network_interfaces": '(allow sysctl-read (sysctl-name "net.routetable.0.0.3.0"))',
}


def _tool_rules(options: CommandSandbox) -> tuple[str, ...]:
    rules = _TOOL_RULES + tuple(_SYSTEM_INFO[name] for name in options.get("system_info", []))
    if not options.get("local_services"):
        return rules
    return rules + _LOCAL_SERVICES + (_LOCAL_UDP if options.get("local_udp") else ())


class BoundaryUnavailable(OSError):
    """No eligible project command boundary for this physical launch."""


def _command_environment(environment: Mapping[str, str], scratch: Path) -> dict[str, str]:
    # Never pass the parent's shell, access tokens, agent binding or dynamic-loader
    # configuration through to project code.
    child = {
        key: value
        for key, value in environment.items()
        if key in {"LANG", "LC_ALL", "LC_CTYPE", "PATH", "TZ"}
    }
    child.update(
        HOME=str(scratch),
        TMPDIR=str(scratch),
        XDG_CACHE_HOME=str(scratch),
        RUFF_CACHE_DIR=str(scratch),
        MYPY_CACHE_DIR=str(scratch),
        UV_CACHE_DIR=str(scratch),
        PYTHONDONTWRITEBYTECODE="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return child


def sandbox_command(
    argv: list[str],
    cwd: Path,
    scratch: Path,
    *,
    writable: Sequence[Path] = (),
    writable_files: Sequence[Path] = (),
    protected: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
    workspace: PrivateWorkspace | None = None,
) -> tuple[list[str], dict[str, str]]:
    if sys.platform != "darwin" or not os.access(SANDBOX, os.X_OK):
        raise BoundaryUnavailable("Project command requires the qualified macOS command sandbox")
    if os.geteuid() == 0:
        raise BoundaryUnavailable("Project command sandbox requires an unprivileged macOS user")
    child = _command_environment(os.environ if env is None else env, scratch)
    if workspace is not None:
        child["HOME"] = str(workspace.home)
        child["xcrun_db"] = str(scratch / "xcrun_db")
        writable = (*writable, workspace.home, *workspace.writable)
        writable_files = (*writable_files, *workspace.writable_files)
    executable = _check_launcher(argv[0], cwd, child, workspace)
    effective = [
        str(SANDBOX),
        "-D",
        f"SCRATCH={scratch}",
    ]
    policy = list(_MACOS_POLICY)
    if workspace is not None:
        policy.extend(_tool_rules(workspace.options))
    for index, folder in enumerate(writable):
        path_to_write = folder.resolve(strict=True)
        if path_to_write != folder or not folder.is_dir() or cwd.is_relative_to(folder):
            raise BoundaryUnavailable("Project command write directory is not a disposable sibling")
        name = f"WRITE{index}"
        effective.extend(["-D", f"{name}={folder}"])
        policy.append(_WRITE_RULE.format(name))
    if workspace is not None and workspace.options.get("writable_parents"):
        # Gradle checks File.canWrite on each project directory. Match the directory
        # itself, never its contents, and never a parent in the source checkout.
        for index, parent in enumerate(sorted({p.parent for p in workspace.writable})):
            if not parent.is_relative_to(workspace.project):
                raise BoundaryUnavailable("Expected a private output parent")
            name = f"PARENT{index}"
            effective.extend(["-D", f"{name}={parent}"])
            policy.append(_PARENT_RULE.format(name))
    for index, output_path in enumerate(writable_files):
        if (
            output_path.resolve() != output_path
            or output_path.is_dir()
            or not output_path.parent.is_dir()
        ):
            raise BoundaryUnavailable("Project command output must name a private regular file")
        name = f"OUTPUT{index}"
        effective.extend(["-D", f"{name}={output_path}"])
        policy.append(_OUTPUT_RULE.format(name))
    # These are physical paths. Also deny their resolved targets when a legacy path
    # redirects to a different volume.
    for index, folder in enumerate(protected):
        for suffix, protected_path in enumerate(sorted({folder, folder.resolve()})):
            if any(
                path.is_relative_to(protected_path)
                for path in (scratch, *writable, *writable_files)
            ):
                raise BoundaryUnavailable("Project command scratch overlaps protected state")
            name = f"PROTECTED{index}_{suffix}"
            effective.extend(["-D", f"{name}={protected_path}"])
            policy.append(_PROTECTED_RULE.format(name))
    effective.extend(["-p", "\n".join(policy)])
    probe = subprocess.run(
        [*effective, "/usr/bin/true"],
        cwd=cwd,
        env=child,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
        check=False,
    )
    if probe.returncode != 0:
        reason = probe.stderr.decode(errors="replace").strip()[:512]
        raise BoundaryUnavailable(f"macOS command sandbox refused the policy: {reason}")
    return [*effective, executable, *argv[1:]], child


def state_paths(root: Path) -> tuple[Path, ...]:
    """Include source-mode and installed Local control stores."""
    from factory.database.sqlite.adapter import project_store
    from factory.isolated_runs.docker import RUNTIME, SCRATCH
    from factory.project.profile_io import detached_config_project

    selection = project_store(root)
    legacy = (root / ".factory/memory", root / ".factory/diagnostics")
    if detached_config_project(root) is not None:
        return (*legacy, Path(SCRATCH), Path(RUNTIME))
    if selection is None:
        return legacy
    return (
        *legacy,
        selection.installation.projects,
        selection.control_state,
        selection.state_home,
    )


def _personal_local_project(root: Path) -> ProjectLocations:
    from factory.database.sqlite.adapter import project_store
    from factory.project.profile_io import bound_project_locations

    selection = project_store(root)
    if (
        sys.platform not in {"darwin", "linux"}
        or selection is None
        or os.geteuid() == 0
        or selection.installation.is_source
        or selection != bound_project_locations(root)
        or selection.workspace.root.directory != root
    ):
        raise BoundaryUnavailable("Host commands require an approved personal Local project")
    return selection


def require_trusted_local_check_host(root: Path) -> ProjectLocations:
    """Check the installed project approval before a personal Local run."""
    from factory.project.initialize import require_trust

    selection = _personal_local_project(root)
    try:
        require_trust(selection)
    except (OSError, ValueError) as exc:
        raise BoundaryUnavailable(f"Trusted Local project approval unavailable: {exc}") from exc
    return selection


def _require_trusted_local_launch(root: Path) -> None:
    from factory.database.sqlite.isolated_run_registry import Registry
    from factory.isolated_runs.binding import control_directory, read_binding, require_copy_grant
    from factory.isolated_runs.project import run_directory
    from factory.isolated_runs.service import launch_generation, protected_directory
    from factory.project.initialize import require_run_command_trust

    selection = _personal_local_project(root)
    directory = control_directory()
    run_id = selection.run_id
    if (
        run_id is None
        or directory
        != run_directory(selection.project.checkout.root.directory, run_id) / "receiver"
    ):
        raise BoundaryUnavailable("Host commands require the bound Local receiver reservation")
    assert directory is not None
    try:
        protected_directory(directory, os.geteuid(), 0o077)
        binding = read_binding(directory)
        registry = Registry(selection.project.checkout.root.directory)
        run = registry.get(run_id)
        scope = binding.worker_scope
        if (
            binding.mode not in {"shared", "worktree"}
            or binding.opensandbox
            or binding.sandbox_worker_groups
            or binding.local_generation != launch_generation(selection.installation)
            or binding.workspace != str(root)
            or binding.run_id != run_id
            or scope is None
            or scope.address.run_id != run_id
            or scope.address.factory_id != registry.project_id()
            or scope.resource_id != str(root)
            or scope.start_attempt_id != run.start_attempt_id
            or not run.reserved
            or run.result is not None
            or run.stop_reason is not None
            or run.mode != binding.mode
            or run.target is not None
            or run.resource_id != str(root)
            or run.intake is None
            or run.intake != binding.intake
            or run.config_path != binding.config_path
            or run.copy_grant is None
            or run.copy_grant.checkout != selection.workspace
            or run.copy_grant.token != binding.copy_token
            or (directory / "stop.json").exists()
        ):
            raise BoundaryUnavailable("Host command differs from its active Local receiver")
        require_copy_grant(root, binding)
        approved_base = run.original_head or (run.base.commit if run.base is not None else None)
        if approved_base is None:
            raise BoundaryUnavailable("Local run has no approved Git base")
        require_run_command_trust(selection, approved_base)
    except ValueError as exc:
        raise BoundaryUnavailable(f"Local reservation unavailable: {exc}") from exc


def _trusted_local_command(
    argv: list[str],
    cwd: Path,
    root: Path,
    scratch: Path,
    protected: Sequence[Path],
    env: Mapping[str, str],
    *,
    developer: bool = False,
    workspace: WorktreeCopy | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Run on the user's host. Direct source and installed receivers have different authority."""
    from factory.isolated_runs.binding import control_directory

    if sys.platform not in {"darwin", "linux"} or os.geteuid() == 0:
        raise BoundaryUnavailable("Trusted Local requires an unprivileged macOS or Linux user")
    if developer and _unbound_source(root):
        if control_directory() is not None:
            raise BoundaryUnavailable("Trusted Local source checks require a direct invocation")
    else:
        _require_trusted_local_launch(root)
    private = (root, *(path.resolve() for path in protected))
    if any(scratch.is_relative_to(path) for path in private):
        raise BoundaryUnavailable("Local command scratch overlaps project or control state")
    if developer:
        child = _developer_environment(env, private[1:])
        home = Path(child.get("HOME", ""))
        if not home.is_absolute() or not home.is_dir() or not child["PATH"]:
            raise BoundaryUnavailable("Trusted Local requires a developer HOME and absolute PATH")
        if not (workspace.source_cwd if workspace else cwd).is_relative_to(root):
            raise BoundaryUnavailable("Trusted Local requires a project working directory")
    else:
        child = _linux_environment(env, scratch, private[1:])
    executable = _check_launcher(argv[0], cwd, child, workspace, private[1:])
    return [executable, *argv[1:]], child


def _detached_linux_command(
    argv: list[str],
    cwd: Path,
    root: Path,
    scratch: Path,
    protected: Sequence[Path],
    env: Mapping[str, str],
    *,
    ocr_context: Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    from factory.isolated_runs.binding import control_directory, read_binding
    from factory.isolated_runs.docker import RUNTIME_PYTHON, SCRATCH
    from factory.isolated_runs.linux_supervisor import DOCKER_WORKER_ID
    from factory.project.profile_io import detached_config_project

    selected = detached_config_project(root)
    directory = control_directory()
    if (
        selected is None
        or directory != Path(SCRATCH)
        or sys.platform != "linux"
        or os.geteuid() != 0
        or Path(sys.executable) != Path(RUNTIME_PYTHON)
        or any(scratch.is_relative_to(path) for path in (root, *protected))
    ):
        raise BoundaryUnavailable("Docker command requires its bound detached receiver")
    assert directory is not None
    binding = read_binding(directory)
    if (
        binding.workspace != str(root)
        or binding.detached_runtime_sha256 is None
        or (directory / "stop.json").exists()
    ):
        raise BoundaryUnavailable("Docker command reservation has changed or stopped")
    child = _linux_environment(env, scratch, protected)
    if ocr_context is not None:
        from factory.isolated_runs.service import protected_directory
        from factory.ocr import resolve_ocr

        if (
            ocr_context.parent != Path("/tmp")
            or not ocr_context.name.startswith("factory-ocr-rule-")
            or ocr_context.resolve(strict=True) != ocr_context
            or cwd != ocr_context / "repo"
            or argv[0] != str(resolve_ocr(root).path)
            or argv[1:5] != ["delegate", "rule", "--format", "json"]
            or not (
                argv[5:6] == ["--"]
                or argv[5:8] == ["--rule", str(ocr_context / "rules.json"), "--"]
            )
        ):
            raise BoundaryUnavailable(
                "Docker OCR requires its pinned executable and synthetic context"
            )
        protected_directory(ocr_context, os.geteuid())
        protected_directory(cwd, os.geteuid())
        child.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="safe.directory",
            GIT_CONFIG_VALUE_0=str(cwd),
        )
    elif not cwd.is_relative_to(root):
        raise BoundaryUnavailable("Docker command cwd differs from the approved checkout")
    executable = _command_executable(argv[0], cwd, child, protected)
    if executable is None:
        raise FileNotFoundError(f"Project command executable unavailable: {argv[0]}")
    os.chown(scratch, DOCKER_WORKER_ID, DOCKER_WORKER_ID)
    launcher = selected[0].engine / "factory/isolated_runs/linux_supervisor.py"
    return [
        RUNTIME_PYTHON,
        "-I",
        "-B",
        str(launcher),
        "--project-check",
        executable,
        *argv[1:],
    ], child


def _linux_environment(
    env: Mapping[str, str], scratch: Path, protected: Sequence[Path]
) -> dict[str, str]:
    child = _command_environment(env, scratch)
    child.update(
        XDG_CONFIG_HOME=str(scratch), XDG_DATA_HOME=str(scratch), XDG_STATE_HOME=str(scratch)
    )
    child["PATH"] = _local_path(child, protected)
    return child


def _local_path(env: Mapping[str, str], protected: Sequence[Path]) -> str:
    return os.pathsep.join(
        entry
        for entry in env.get("PATH", os.defpath).split(os.pathsep)
        if Path(entry).is_absolute()
        and not any(Path(entry).resolve().is_relative_to(path) for path in protected)
    )


def _developer_environment(env: Mapping[str, str], protected: Sequence[Path]) -> dict[str, str]:
    # Keep host tool discovery, user settings and caches. Do not forward the
    # controller's environment wholesale. This is not isolation from the user.
    keys = (
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
    )
    child = {key: env[key] for key in keys if key in env}
    child["PATH"] = _local_path(env, protected) if "PATH" in env else ""
    child["GIT_OPTIONAL_LOCKS"] = "0"
    return child


def _command_executable(
    argument: str, cwd: Path, child: Mapping[str, str], protected: Sequence[Path] | None = None
) -> str | None:
    command = str(cwd / argument) if os.path.dirname(argument) else argument
    path = (
        os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path(child))
        if protected is None
        else child["PATH"]
    )
    executable = which(command, path=path)
    if executable and any(
        Path(executable).resolve().is_relative_to(path) for path in (protected or ())
    ):
        return None
    return executable


def _check_launcher(
    argument: str,
    cwd: Path,
    child: Mapping[str, str],
    workspace: CheckWorkspace | None,
    protected: Sequence[Path] | None = None,
) -> str:
    executable = _command_executable(argument, cwd, child, protected)
    if executable is None:
        raise FileNotFoundError(f"Project command executable unavailable: {argument}")
    if workspace is not None and cwd != workspace.source_cwd:
        source = _command_executable(argument, workspace.source_cwd, child, protected)
        if source != executable:
            digest = _resolved_executable(source)[1]
            if (
                source is None
                or os.path.relpath(source, workspace.source_cwd) != os.path.relpath(executable, cwd)
                or digest is None
                or _resolved_executable(executable)[1] != digest
            ):
                raise BoundaryUnavailable("Private command launcher differs from the checkout")
    return executable


def _resolved_executable(executable: str | None) -> tuple[str | None, str | None]:
    if executable is None:
        return None, None
    path = Path(executable)
    try:
        if not path.is_file():
            return executable, None
        with path.open("rb") as stream:
            return executable, file_digest(stream, "sha256").hexdigest()
    except OSError:
        return executable, None


def _unbound_source(root: Path) -> bool:
    """The source CLI and checker run from .factory/tooling, never an installed engine."""
    from factory.database.sqlite.adapter import project_store
    from factory.paths import TOOLING_ROOT
    from factory.project.profile_io import bound_project_locations

    return (
        TOOLING_ROOT.parts[-2:] == (".factory", "tooling")
        and bound_project_locations() is None
        and project_store(root) is None
    )


def _source_checkout(root: Path) -> bool:
    return sys.platform in {"linux", "win32"} and _unbound_source(root)


def _protected_roots(root: Path, sandbox: SandboxPolicy | None) -> tuple[Path, ...]:
    paths = state_paths(root)
    if isinstance(sandbox, dict) and sandbox.get("hide_checkout_and_home"):
        if sys.platform != "darwin":
            raise BoundaryUnavailable("Host file restrictions require a private macOS check")
        import pwd

        # A build JVM may consult the account record independently of HOME.
        account = Path(pwd.getpwuid(os.getuid()).pw_dir)
        configured = Path.home()
        if not account.is_absolute() or not configured.is_absolute():
            raise BoundaryUnavailable("Expected absolute home directories")
        paths = (*paths, root, configured, account)
    return paths


def _command_settings(
    root: Path,
    env: Mapping[str, str] | None,
    *,
    developer: bool = False,
    sandbox: SandboxPolicy | None = None,
) -> tuple[dict[str, str], list[Path], list[Path] | None]:
    """Project the physical boundary onto stable paths for receipt comparisons."""
    environment = os.environ if env is None else env
    # Each launch gets different private paths for the same scratch roles.
    scratch = Path("<private-scratch>")
    protected = sorted(
        {path for folder in _protected_roots(root, sandbox) for path in (folder, folder.resolve())}
    )
    if developer or (sys.platform == "linux" and not _source_checkout(root)):
        resolved = sorted({folder.resolve() for folder in protected})
        if developer:
            return _developer_environment(environment, resolved), protected, resolved
        return _linux_environment(environment, scratch, resolved), protected, resolved
    return _command_environment(environment, scratch), protected, None


def make_for_project(root: Path, cwd: Path, env: Mapping[str, str]) -> str:
    """Pin the checker Make launcher using the same search as the physical command."""
    child, _, restricted = _command_settings(root, env)
    if make := _command_executable("make", cwd, child, restricted):
        return str(Path(make).resolve())
    raise ValueError("Factory checks require the make executable")


class CommandConditions(TypedDict):
    environment: dict[str, str]
    executable: str | None
    executable_sha256: str | None
    boundary: object
    protected: list[str]


def command_conditions(
    root: Path,
    cwd: Path,
    argument: str | None,
    *,
    env: Mapping[str, str] | None = None,
    checker: bool = False,
    sandbox: SandboxPolicy | None = None,
    homes: dict[str, str] | None = None,
) -> CommandConditions:
    """Describe the Local launch semantics without allocating scratch or granting authority."""
    from factory.project.profile_io import detached_config_project

    child, protected, restricted = _command_settings(
        root, env, developer=sandbox == "trusted-local", sandbox=sandbox
    )
    executable = _command_executable(argument, cwd, child, restricted) if argument else None
    # Checker routes launch absolute, resolved Make rather than its PATH entry.
    if checker and executable:
        executable = str(Path(executable).resolve())
    policy: object = "trusted-local"
    if sandbox == "trusted-local":
        policy = [
            sandbox,
            "source" if _unbound_source(root) else "installed",
            needs_worktree_copy(root),
        ]
    elif _source_checkout(root):
        policy = "trusted-source"
    elif detached_config_project(root) is not None:
        policy = "detached-docker"
    elif restricted is None:
        policy = [
            list(_resolved_executable(str(SANDBOX) if os.access(SANDBOX, os.X_OK) else None)),
            list(_MACOS_POLICY),
            _WRITE_RULE,
            _OUTPUT_RULE,
            _PROTECTED_RULE,
        ]
    if isinstance(sandbox, dict):
        child["HOME"] = "<private-home>"
        child["xcrun_db"] = "<private-scratch>/xcrun_db"
        seed = None
        if name := sandbox.get("home"):
            if homes is None:
                homes = {}
            if name not in homes:
                homes[name] = home_identity(name)
            seed = homes[name]
        rules = _tool_rules(sandbox)
        if sandbox.get("writable_parents"):
            rules += (_PARENT_RULE,)
        policy = [policy, sandbox, list(rules), seed]
    launcher, digest = _resolved_executable(executable)
    return {
        "environment": child,
        "executable": launcher,
        "executable_sha256": digest,
        "boundary": [sys.platform, policy],
        "protected": [str(path) for path in protected],
    }


def run_project_process(
    execution: object,
    cwd: Path,
    output: Path,
    on_started: Callable[[int], None] | None = None,
    *,
    project_root: Path,
    stderr: Path | None = None,
    input_bytes: bytes | None = None,
    separate_group: bool = True,
    on_deadline: Callable[[int, float], None] | None = None,
    env: Mapping[str, str] | None = None,
    writable: Sequence[Path] = (),
    writable_files: Sequence[Path] = (),
    ocr_context: Path | None = None,
    workspace: CheckWorkspace | None = None,
) -> ProcessResult:
    from factory.project.profile_io import detached_config_project

    with tempfile.TemporaryDirectory() as temporary:
        scratch = Path(temporary).resolve()

        def spawn(
            argv: list[str],
            *,
            cwd: Path,
            stdin: BinaryIO | int,
            stdout: BinaryIO,
            stderr: BinaryIO,
            start_new_session: bool,
        ) -> Process:
            if any(
                path.resolve().is_relative_to(project_root.resolve()) for path in writable_files
            ):
                raise BoundaryUnavailable("Project command outputs require a private working copy")
            policy = execution.get("sandbox") if isinstance(execution, dict) else None
            if isinstance(policy, dict) and not isinstance(workspace, PrivateWorkspace):
                raise BoundaryUnavailable("Registered sandbox requires a prepared check workspace")
            if isinstance(workspace, PrivateWorkspace) and (
                policy != workspace.options
                or workspace.source_root != project_root.resolve()
                or writable
                or writable_files
                or ocr_context is not None
            ):
                raise BoundaryUnavailable("Private workspace differs from registered sandbox")
            protected = (*_protected_roots(project_root, policy), *logs)
            if workspace is not None and cwd != workspace.cwd:
                raise BoundaryUnavailable("Registered check workspace differs from launch")
            developer = policy == "trusted-local"
            detached = detached_config_project(project_root) is not None
            if developer and (writable or writable_files or ocr_context or detached):
                raise BoundaryUnavailable("Trusted Local requires a local project check")
            if isinstance(workspace, PrivateWorkspace) and (developer or sys.platform != "darwin"):
                raise BoundaryUnavailable("Private workspace requires the macOS command sandbox")
            if isinstance(workspace, WorktreeCopy) != (
                developer and needs_worktree_copy(project_root)
            ):
                raise BoundaryUnavailable(
                    "Trusted Local workspace differs from the selected checkout"
                )
            if not developer and _source_checkout(project_root):
                environment = _command_environment(os.environ if env is None else env, scratch)
                executable = _command_executable(argv[0], cwd, environment)
                if executable is None:
                    raise FileNotFoundError(f"Project command executable unavailable: {argv[0]}")
                command = [executable, *argv[1:]]
            elif detached:
                command, environment = _detached_linux_command(
                    argv,
                    cwd.resolve(strict=True),
                    project_root,
                    scratch,
                    protected,
                    os.environ if env is None else env,
                    ocr_context=ocr_context,
                )
            elif developer or sys.platform == "linux":
                command, environment = _trusted_local_command(
                    argv,
                    cwd.resolve(strict=True),
                    project_root,
                    scratch,
                    protected,
                    os.environ if env is None else env,
                    developer=developer,
                    workspace=workspace if isinstance(workspace, WorktreeCopy) else None,
                )
            elif sys.platform == "darwin":
                command, environment = sandbox_command(
                    argv,
                    cwd.resolve(strict=True),
                    scratch,
                    writable=writable,
                    writable_files=writable_files,
                    protected=protected,
                    env=env,
                    workspace=workspace if isinstance(workspace, PrivateWorkspace) else None,
                )
            else:
                raise BoundaryUnavailable("Unsupported installed project command platform")
            return start_process(
                command,
                cwd=cwd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=start_new_session,
                env=environment,
                pipe_logs=os.name == "posix",
            )

        logs = (output,) if stderr is None else (output, stderr)
        result = run_process(
            execution,
            cwd,
            output,
            on_started,
            stderr=stderr,
            input_bytes=input_bytes,
            popen=spawn,
            separate_group=separate_group,
            on_deadline=on_deadline,
        )
        if isinstance(workspace, WorktreeCopy) and not result["error"]:
            try:
                workspace.verify()
            except (ValueError, OSError) as exc:
                result["error"] = str(exc)
        return result


def capture_project_command(
    argv: list[str],
    cwd: Path,
    *,
    project_root: Path,
    timeout: int,
    env: Mapping[str, str] | None = None,
    writable: Sequence[Path] = (),
    output_limit: int = 65_536,
    ocr_context: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Capture bounded preparation diagnostics without giving out host file handles."""
    with tempfile.TemporaryDirectory() as temporary:
        stdout, stderr = Path(temporary) / "out", Path(temporary) / "err"
        result = run_project_process(
            {"argv": argv, "cwd": ".", "timeout_seconds": timeout},
            cwd,
            stdout,
            stderr=stderr,
            env=env,
            project_root=project_root,
            writable=writable,
            ocr_context=ocr_context,
        )
        if result["error"] or result["exit_code"] is None:
            raise BoundaryUnavailable(result["error"] or "Project command did not exit")
        with stdout.open("rb") as out, stderr.open("rb") as err:
            out_data, err_data = out.read(output_limit + 1), err.read(output_limit + 1)
            if max(len(out_data), len(err_data)) > output_limit:
                raise ValueError("Project command preparation output exceeded its size limit")
            return subprocess.CompletedProcess(
                argv,
                result["exit_code"],
                out_data.decode(errors="replace"),
                err_data.decode(errors="replace"),
            )
