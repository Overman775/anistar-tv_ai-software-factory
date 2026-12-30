"""Local installation identity and host capabilities for Control."""

import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

from factory.environment import ISOLATED_CONTROL, settings
from factory.git_environment import checkout_environment
from factory.locations import Installation, ProjectLocations, physical_checkout
from factory.paths import RUNTIME_PYTHON, SCRATCH
from factory.project.profile_io import bound_project_locations
from factory.runtime.workflow_core import Invalid, digest, graph_identity, relative, require
from factory.source_digest import source_digest

CONTROL_BOOTSTRAP = "FACTORY_CONTROL_BOOTSTRAP"


def protected_directory(path: Path, uid: int, forbidden: int = 0o022) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise Invalid(f"Factory requires a protected directory: {path}") from None
    require(
        path.resolve() == path
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == uid
        and not info.st_mode & forbidden,
        f"Factory requires a protected directory: {path}",
    )


def detached_receiver_command(runtime_sha256: str, action: str, *details: str) -> tuple[str, ...]:
    return (
        RUNTIME_PYTHON,
        "-I",
        "-B",
        "-c",
        "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
        "runpy.run_module('factory.isolated_runs.receiver',run_name='__main__',alter_sys=True)",
        str(Path(__file__).parents[2]),
        "--detached-runtime",
        runtime_sha256,
        action,
        SCRATCH,
        *details,
    )


def installed_launcher(installation: Installation) -> Path:
    require(not installation.is_source and os.name == "posix", "Installed Control requires POSIX")
    home = installation.home.directory
    info = home.stat()
    require(
        installation.home.physical_key == (info.st_dev, info.st_ino), "Factory installation changed"
    )
    for path in (home, installation.engine):
        protected_directory(path, os.geteuid())
    path = home / "bin/factory"
    require(
        path.is_file() and not path.is_symlink() and os.access(path, os.X_OK),
        f"Installed Factory launcher unavailable: {path}. Repair the selected installation.",
    )
    protected_directory(path.parent, os.geteuid())
    info = path.stat()
    require(
        info.st_uid == os.geteuid() and info.st_nlink == 1 and not info.st_mode & 0o022,
        f"Unsafe installed Factory launcher: {path}",
    )
    return path


def installed_interpreter(installation: Installation) -> Path:
    home = installation.home.directory
    python = home / ".venv/bin/python"
    require(
        python.is_file() and os.access(python, os.X_OK),
        f"Installed Python unavailable: {python}. Repair the selected installation.",
    )
    for path in (home / ".venv", home / ".venv/bin"):
        protected_directory(path, os.geteuid())
    return python


def require_installed_interpreter(installation: Installation) -> None:
    require(
        Path(sys.executable) == installed_interpreter(installation)
        and Path(sys.prefix) == installation.home.directory / ".venv",
        "Running Python differs from the selected installation",
    )


def launch_generation(installation: Installation) -> str:
    launcher = installed_launcher(installation)
    python = installed_interpreter(installation)
    config = relative(installation.home.directory, ".venv/pyvenv.cfg")
    return graph_identity(
        [
            digest(launcher.read_bytes()),
            str(python.resolve(strict=True)),
            digest(python.read_bytes()),
            digest(config.read_bytes()),
            source_digest(installation.engine / "factory"),
        ]
    )


def installed_launch_environment(workspace: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in checkout_environment().items()
        if not name.upper().startswith(("PYTHON", "LD_", "DYLD_"))
        and name not in {ISOLATED_CONTROL, CONTROL_BOOTSTRAP, "ENV", "BASH_ENV"}
        and not name.startswith(("FACTORY_PILOT_", "FACTORY_LINUX_SUPERVISOR_"))
    }
    env["PATH"] = os.pathsep.join(
        path
        for path in os.get_exec_path(env)
        if Path(path).is_absolute() and not Path(path).resolve().is_relative_to(workspace)
    )
    return env


def installed_native_path(root: Path) -> str:
    require(
        bound_project_locations(root) is not None,
        "Native Local requires a bound personal installation",
    )
    require(
        sys.platform in {"darwin", "linux"} and os.geteuid() > 0,
        "Native Local requires an unprivileged user on macOS or Linux",
    )
    if sys.platform == "linux":
        require(
            Path("/proc/self/stat").is_file() and hasattr(socket, "SO_PEERCRED"),
            "Native Local on Linux requires procfs process identity and Unix socket peer credentials",
        )
    return installed_launch_environment(root)["PATH"]


def require_owner(root: Path) -> bool:
    """Authorize this checkout's local entry point and return its service mode."""
    require(
        not Path("/factory-run").is_dir(),
        "Owner entry is unavailable in Docker",
    )
    if settings().get(ISOLATED_CONTROL):
        from factory.isolated_runs.binding import control_directory, read_binding

        directory = control_directory()
        assert directory is not None
        require(read_binding(directory).mode != "container", "Owner entry is unavailable in Docker")
    if not (root / ".git").exists():
        return False
    policy = subprocess.run(
        ["git", "-C", str(root), "config", "--local", "--get-all", "factory.controlServiceUid"],
        env=checkout_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    if policy.returncode == 1:
        return False
    require(policy.returncode == 0, "Cannot read the factory Control installation")
    require(sys.platform == "linux", "Persistent Docker Control requires Linux")
    require(
        policy.stdout.splitlines() == [str(os.geteuid())]
        and os.geteuid() != 0
        and root.stat().st_uid == os.geteuid()
        and root.stat().st_mode & 0o077 == 0,
        "Factory Control requires its private checkout and designated OS account",
    )
    return True


def owner_apply_locations(root: Path) -> ProjectLocations:
    from factory.isolated_runs.binding import control_directory
    from factory.project.profile_io import bound_project_locations

    locations = bound_project_locations(root)
    require(
        locations is not None
        and locations.run_id is None
        and control_directory() is None
        and not require_owner(root),
        "Apply requires the original checkout's bound Local owner",
    )
    assert locations is not None
    require(
        locations.workspace == locations.project.checkout == physical_checkout(root),
        "Apply requires the originally attached checkout",
    )
    require(
        locations.workspace.git_dir.device == locations.workspace.root.device,
        "Apply requires Git metadata and working files on the same filesystem",
    )
    return locations
