"""Local maintenance admission and component use."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from factory.database.port import Use
from factory.runtime.workflow_core import Invalid, require

if TYPE_CHECKING:
    from factory.locations import Installation

CORE = frozenset({"engine", "environment", "method"})
_admission: ContextVar[Installation | None] = ContextVar("installation_admission", default=None)


class MaintenanceBlocked(Invalid):
    def __init__(self, blockers: Iterable[Use]):
        self.blockers = tuple(blockers)
        super().__init__(
            "Stop the active factory run before changing its integrations. "
            + "; ".join(
                f"{item.component}: {item.id} ({item.project or 'installation'}): "
                f"{item.reason}. {item.next_action}"
                for item in self.blockers
            )
        )


def identity(paths: Iterable[Path]) -> tuple[tuple[int, int, int] | None, ...]:
    """Identify activation targets across a staged operation, including absence."""
    result: list[tuple[int, int, int] | None] = []
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((info.st_dev, info.st_ino, info.st_ctime_ns))
    return tuple(result)


@contextmanager
def reservation(root: Path) -> Iterator[None]:
    """Publish a reservation against the attachment and activation lock."""
    from factory.database.sqlite.adapter import project_store

    selected = project_store(root)
    if selected is None:
        yield
        return
    installation = selected.installation
    held = _admission.get()
    if held is not None:
        require(held == installation, "Cannot nest admission for another installation")
        yield
        return

    require(os.name == "posix", "Installed Local admission requires POSIX")
    import fcntl

    path = installation.home.directory / "installation.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb+") as file:
        info = os.fstat(file.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe admission lock: {path}")
        fcntl.flock(file.fileno(), fcntl.LOCK_SH)
        require(project_store(root) == selected, "Factory project binding changed")
        with _admission.set(installation):
            yield


@contextmanager
def _use_lock(
    home: Path, name: str, *, exclusive: bool, create: bool = True
) -> Iterator[int | None]:
    if os.name != "posix":
        # The legacy source launcher on Windows retains its venv setup guard.
        yield None
        return
    import fcntl

    path = home / f".{name}.use.lock"
    flags = (os.O_CREAT if create else 0) | (os.O_RDWR if exclusive else os.O_RDONLY)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe use lock: {path}")
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(file.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            action = "Wait for the running operation to exit, then retry."
            raise MaintenanceBlocked(
                [Use(None, "running process", name, "component in use", action)]
            ) from exc
        yield file.fileno()


@contextmanager
def runtime_use(root: Path, *components: str) -> Iterator[tuple[int, ...]]:
    """Hold shared use for synchronous operations and the detached host lifetime."""
    from factory.database.sqlite.adapter import project_store

    selected = project_store(root)
    if selected is None:
        yield ()
        return
    home = selected.installation.home.directory
    with ExitStack() as locks:
        leases = [
            locks.enter_context(_use_lock(home, name, exclusive=False))
            for name in ("environment", *components)
        ]
        yield tuple(lease for lease in leases if lease is not None)


@contextmanager
def environment_use(home: Path, *, replacing: bool = False, source: bool = False) -> Iterator[None]:
    """Shared with bootstrap before it can import runtime dependencies."""
    if replacing:
        prefix = Path(sys.prefix)
        env = home / ".venv"
        require(prefix.resolve() != env.resolve(), f"Stop the running interpreter at {prefix}")
    lock_home = home / "memory" if source else home
    require(not lock_home.is_symlink(), f"Unsafe environment lock directory: {lock_home}")
    lock_home.mkdir(mode=0o700, exist_ok=True, parents=source)
    with _use_lock(lock_home, "environment", exclusive=replacing):
        yield


def blockers(installation: Installation, components: frozenset[str]) -> tuple[Use, ...]:
    from factory.database.provider import current_database

    found = list(current_database().maintenance_uses(installation, components))
    home = installation.home.directory
    for name in sorted(_use_components(components) - {item.component for item in found}):
        try:
            with _use_lock(home, name, exclusive=True, create=False):
                pass
        except FileNotFoundError:
            pass
        except MaintenanceBlocked as exc:
            found.extend(exc.blockers)
    return tuple(found)


def _use_components(components: frozenset[str]) -> frozenset[str]:
    return components | {"environment"} if components & CORE else components


@contextmanager
def activation(
    installation: Installation,
    components: frozenset[str],
    targets: tuple[Path, ...],
    expected: tuple[tuple[int, int, int] | None, ...],
) -> Iterator[None]:
    """Recheck staged targets and published reservations immediately before changing bytes."""
    from factory.locations import installation_lock

    home = installation.home.directory
    require(_admission.get() is None, "Activation cannot run within reservation admission")
    if components & CORE:
        require(
            Path(sys.prefix).resolve() != (home / ".venv").resolve(),
            f"Stop the running interpreter at {sys.prefix}",
        )
    with installation_lock(installation), ExitStack() as uses:
        if waiting := blockers(installation, components):
            raise MaintenanceBlocked(waiting)
        for component in sorted(_use_components(components)):
            uses.enter_context(_use_lock(home, component, exclusive=True))
        require(identity(targets) == expected, "Activation targets changed during preparation")
        yield


def exec_graphify(home: Path, target: str, args: list[str]) -> None:
    """Replace the bootstrap process with a Graphify entry point and transfer its leases."""
    directory = home / "integrations/graphify/installed"
    require(
        target in {"graphify", "python"} and os.name == "posix", "Invalid shared Graphify entry"
    )
    with (
        _use_lock(home, "environment", exclusive=False) as environment,
        _use_lock(home, "graphify", exclusive=False) as component,
    ):
        assert environment is not None and component is not None
        program = directory / "venv/bin" / target
        require(
            directory.resolve(strict=True) == directory and program.is_file(),
            f"Graphify entry point unavailable: {program}",
        )
        os.set_inheritable(environment, True)
        os.set_inheritable(component, True)
        os.execv(str(program), [str(program), *args])
