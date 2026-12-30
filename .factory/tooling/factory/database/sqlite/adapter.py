"""SQLite implementation of the database port. Load only the section in use."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from factory.database.sqlite.layout import SQLITE_SIDECARS, _check_regular_file
from factory.database.sqlite.layout import checked_sqlite_file as checked_sqlite_file

if TYPE_CHECKING:
    from sqlite3 import Connection

    from factory.database.port import Use
    from factory.diagnostics.diagnostic_journal import DiagnosticJournal
    from factory.locations import CheckoutIdentity, Installation, ProjectLocations
    from factory.processes.records import Process, ProcessRepository, ProcessRun
    from factory.runtime.history.history_repository import HistoryRepository
    from factory.runtime.knowledge.case_index import CaseIndex
    from factory.runtime.knowledge.lesson_index import LessonIndex
    from factory.runtime.knowledge.lesson_trace_repository import LessonTraceRepository
    from factory.runtime.knowledge.teacher_job_repository import TeacherJobRepository
    from factory.runtime.observability.export_feed import ExportFeed, ObservationReader
    from factory.runtime.packets.repository import PacketRepository
    from factory.runtime.retro.repository import RetroRepository
    from factory.runtime.run_repository import RunRepository


@dataclass(frozen=True)
class _StorageAuthority:
    locations: ProjectLocations
    directories: dict[Path, tuple[int, int]]
    records: dict[Path, tuple[int, int, bytes]]

    def check(self) -> None:
        from factory.runtime.workflow_core import Invalid, require

        try:
            for path, identity in self.directories.items():
                require(_directory_key(path) == identity, f"Storage authority changed: {path}")
            for path, recorded in self.records.items():
                require(_record(path) == recorded, f"Storage authority changed: {path}")
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise Invalid(f"Storage authority changed: {exc.filename}") from exc


def _directory_key(path: Path) -> tuple[int, int]:
    from factory.runtime.workflow_core import require

    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and path.resolve(strict=True) == path,
        f"Storage authority changed: {path}",
    )
    return info.st_dev, info.st_ino


def _record(path: Path) -> tuple[int, int, bytes]:
    from factory.runtime.workflow_core import require

    info = path.lstat()
    require(stat.S_ISREG(info.st_mode), f"Storage authority changed: {path}")
    return info.st_dev, info.st_ino, path.read_bytes()


def _git_records(checkout: CheckoutIdentity) -> Iterator[Path]:
    marker = checkout.root.directory / ".git"
    if marker != checkout.git_dir.directory:
        yield marker
    if checkout.linked:
        yield checkout.git_dir.directory / "gitdir"
        yield checkout.git_dir.directory / "commondir"


def _authority(locations: ProjectLocations) -> _StorageAuthority:
    from factory.runtime.workflow_core import Invalid

    try:
        directories = {
            path: _directory_key(path) for path in {locations.control_state, locations.state_home}
        }
        records = {locations.control_state / "binding.json", locations.state_home / "binding.json"}
        directories[locations.installation.home.directory] = (
            locations.installation.home.physical_key
        )
        for path in (locations.installation.engine, locations.installation.method):
            directories[path] = _directory_key(path)
        for checkout in (locations.project.checkout, locations.workspace):
            for identity in (checkout.root, checkout.git_dir, checkout.common_dir):
                directories[identity.directory] = identity.physical_key
            records.update(_git_records(checkout))
        authority = _StorageAuthority(
            locations, directories, {path: _record(path) for path in records}
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise Invalid(f"Storage authority changed: {exc.filename}") from exc
    authority.check()
    return authority


_project: ContextVar[_StorageAuthority | None] = ContextVar("sqlite_project", default=None)


@dataclass(frozen=True)
class _DetachedStore:
    installation: Installation
    workspace: Path
    state: Path
    directories: dict[Path, tuple[int, int]]

    def check(self) -> None:
        from factory.runtime.workflow_core import require

        for path, identity in self.directories.items():
            require(_directory_key(path) == identity, f"Detached storage authority changed: {path}")


_detached: ContextVar[_DetachedStore | None] = ContextVar("sqlite_detached", default=None)
WORKFLOW_DATABASE = ".factory/memory/workflow.sqlite3"
REVIEW_DATABASE = ".factory/memory/code-review.sqlite3"


@contextmanager
def use_project_store(locations: ProjectLocations) -> Iterator[None]:
    """Bind one installed operation to its controller-issued checkout and run."""
    from factory.locations import ProjectLocations, resolve_project, resolve_runtime
    from factory.runtime.workflow_core import require

    require(_detached.get() is None, "Conflicting detached storage authority")
    # Pin the directories and records across Git verification, not just after it.
    authority = _authority(locations)
    installation, project = locations.installation, locations.project
    if locations.run_id is None:
        checked = resolve_project(installation, project.checkout.root.directory)
    else:
        # resolve_runtime itself resolves and compares the controlling checkout.
        control = ProjectLocations(installation, project, project.checkout)
        checked = resolve_runtime(control, locations.workspace.root.directory, locations.run_id)
    require(checked == locations, "Project storage selection changed")
    authority.check()
    with _project.set(authority):
        yield


@contextmanager
def use_installed_project(locations: ProjectLocations) -> Iterator[None]:
    """Bind profile and store to the same freshly verified physical selection."""
    from factory.project.profile_io import _bind_verified_project

    with use_project_store(locations), _bind_verified_project(locations):
        yield


@contextmanager
def use_detached_store(
    installation: Installation, workspace: Path, scratch: Path
) -> Iterator[None]:
    """Route a verified detached receiver to its run-local private SQLite store."""
    from factory.runtime.workflow_core import require

    require(_project.get() is None and not installation.is_source, "Conflicting project store")
    _directory_key(scratch)
    info = scratch.stat()
    require(
        info.st_uid == os.geteuid() and not info.st_mode & 0o077, "Detached scratch is not private"
    )
    state = scratch / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    _directory_key(state)
    info = state.stat()
    require(
        info.st_uid == os.geteuid() and not info.st_mode & 0o077, "Detached state is not private"
    )
    paths = (installation.home.directory, workspace, scratch, state)
    authority = _DetachedStore(
        installation, workspace, state, {p: _directory_key(p) for p in paths}
    )
    require(_detached.get() in (None, authority), "Conflicting detached storage authority")
    with _detached.set(authority):
        yield


def _storage_home(root: Path, *, control: bool) -> Path | None:
    from factory.runtime.workflow_core import require

    authority = _project.get()
    if authority is None:
        detached = _detached.get()
        if detached is None:
            return None
        detached.check()
        require(root == detached.workspace, f"Checkout is outside detached storage binding: {root}")
        return detached.state
    require(root.is_absolute(), f"Project storage requires an absolute checkout path: {root}")
    authority.check()
    selected = authority.locations
    checkout = root.resolve(strict=True)
    workspace = selected.workspace.root.directory
    controller = selected.project.checkout.root.directory
    require(
        checkout in {workspace, controller},
        f"Checkout is outside the active project storage binding: {root}",
    )
    if control or checkout != workspace:
        return selected.control_state
    return selected.state_home


def _storage_path(root: Path, name: str, *, control: bool, review: bool) -> Path:
    from factory.runtime.workflow_core import relative, require

    home = _storage_home(root, control=control)
    if home is None:
        if review:
            from factory.runtime.workspace import runtime_checkout

            root = runtime_checkout(root)
        return relative(root.resolve(), name)
    require(
        name.startswith(".factory/") and Path(name).as_posix() == name,
        f"Expected a canonical Factory storage path: {name}",
    )
    return relative(home, name.removeprefix(".factory/"))


def storage_file(root: Path, name: str, *, control: bool = False, review: bool = False) -> Path:
    """Locate a physical file while preserving the logical checkout-relative name."""
    path = _storage_path(root, name, control=control, review=review)
    _check_regular_file(path)
    return path


def storage_directory(
    root: Path, name: str, *, control: bool = False, review: bool = False
) -> Path:
    from factory.runtime.workflow_core import require

    path = _storage_path(root, name, control=control, review=review)
    require(not path.exists() or path.is_dir(), f"Expected a storage directory: {path}")
    return path


def project_store(root: Path) -> ProjectLocations | None:
    """Return the authenticated selection for trusted local subprocess launch."""
    authority = _project.get()
    if authority is None:
        return None
    _storage_home(root, control=False)
    return authority.locations


def installed_method(root: Path) -> Path | None:
    """Use the method of the same authenticated installation as the state."""
    detached = _detached.get()
    if detached is not None:
        _storage_home(root, control=False)
        return detached.installation.method
    selected = project_store(root)
    return selected.installation.method if selected is not None else None


@contextmanager
def storage_lock(
    root: Path, name: str, *, wait: bool = False, review: bool = False, control: bool = False
) -> Iterator[None]:
    """Acquire the lock for the same physical authority as the related database."""
    from factory.paths import MEMORY
    from factory.runtime.workflow_core import lock

    path = storage_file(root, name, review=review, control=control)
    if _project.get() is not None and name.startswith(f"{MEMORY}/"):
        # A first lookup can take a cache lock before Control provisions memory.
        storage_directory(root, MEMORY, control=control).mkdir(mode=0o700, exist_ok=True)
    with lock(path, wait=wait):
        authority = _project.get()
        if authority is not None:
            authority.check()
        yield


def workflow_database_path(root: Path, *, control: bool = False) -> Path:
    return checked_sqlite_file(storage_file(root, WORKFLOW_DATABASE, control=control))


def review_database_path(root: Path) -> Path:
    return checked_sqlite_file(storage_file(root, REVIEW_DATABASE, review=True))


@dataclass(frozen=True)
class ArtifactPlacement:
    control: tuple[int, int]
    source: tuple[int, int] | None
    # A live receipt must recheck the verified checkout. A closed capture only
    # retains the physical file identities and may outlive the checkout.
    _runtime: _StorageAuthority | None = field(default=None, compare=False, repr=False)

    @property
    def same_file(self) -> bool:
        return self.control == self.source

    def check_owner(self) -> None:
        """Check the inventory under attachment admission, before opening the writer."""
        from factory.locations import check_project_binding

        if self._runtime is not None:
            check_project_binding(self._runtime.locations)

    def matches(self, root: Path, run_id: str, workspace: Path | None) -> bool:
        """Revalidate the original directories, Git records, bindings and both files."""
        return _placement(root, run_id, workspace, self._runtime) == self


def artifact_file(path: Path) -> tuple[int, int] | None:
    """Identify a database only after its path has been resolved by the adapter."""
    from factory.runtime.workflow_core import require

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe artifact storage file")
    return info.st_dev, info.st_ino


def artifact_source_path(root: Path, run_id: str) -> Path:
    """Resolve the store inside the receiver's already validated run binding."""
    from factory.runtime.workflow_core import require

    selected = project_store(root)
    if selected is not None:
        require(
            selected.run_id == run_id and selected.workspace.root.directory == root,
            "Artifact source is outside the active Runtime binding",
        )
    return workflow_database_path(root)


def artifact_placement(root: Path, run_id: str, workspace: Path | None) -> ArtifactPlacement:
    """Resolve Git outside SQLite, pinning the records across checkout verification."""
    from factory.locations import resolve_project, resolve_runtime
    from factory.runtime.workflow_core import require

    runtime = None
    selected = project_store(root)
    if workspace is not None and selected is not None:
        owner = resolve_project(selected.installation, selected.project.checkout.root.directory)
        require(owner is not None and owner.project == selected.project, "Artifact owner changed")
        assert owner is not None
        with use_project_store(resolve_runtime(owner, workspace, run_id)):
            runtime = _project.get()
            assert runtime is not None
    return _placement(root, run_id, workspace, runtime)


def _placement(
    root: Path, run_id: str, workspace: Path | None, runtime: _StorageAuthority | None
) -> ArtifactPlacement:
    from factory.runtime.workflow_core import require

    control = artifact_file(workflow_database_path(root, control=True))
    require(control is not None, "Artifact Control store is unavailable")
    assert control is not None
    if workspace is None:
        # The remote resource is checked by the Registry. It has no local SQLite path.
        return ArtifactPlacement(control, None)
    if runtime is None:
        require(project_store(root) is None, "Missing installed artifact authority")
        source = artifact_file(workflow_database_path(workspace))
    else:
        selected = project_store(root)
        require(
            selected is not None
            and selected.installation == runtime.locations.installation
            and selected.project == runtime.locations.project,
            "Artifact owner changed",
        )
        with _project.set(runtime):
            source = artifact_file(artifact_source_path(workspace, run_id))
    return ArtifactPlacement(control, source, runtime)


class SQLiteDatabaseBackend:
    """Route each operation to the SQLite database that owns its data."""

    @property
    def processes(self) -> ProcessRepository:
        from factory.database.sqlite import sqlite_process_repository

        return sqlite_process_repository

    @property
    def runs(self) -> RunRepository:
        from factory.database.sqlite import sqlite_run_repository

        return sqlite_run_repository

    @property
    def history(self) -> HistoryRepository:
        from factory.database.sqlite import sqlite_history_repository

        return sqlite_history_repository

    @property
    def packets(self) -> PacketRepository:
        from factory.database.sqlite import sqlite_packet_repository

        return sqlite_packet_repository

    @property
    def teacher(self) -> TeacherJobRepository:
        from factory.database.sqlite import sqlite_teacher_job_repository

        return sqlite_teacher_job_repository

    @property
    def lessons(self) -> LessonIndex:
        from factory.database.sqlite import sqlite_lesson_index

        return sqlite_lesson_index

    @property
    def traces(self) -> LessonTraceRepository:
        from factory.database.sqlite import sqlite_lesson_trace_repository

        return sqlite_lesson_trace_repository

    @property
    def cases(self) -> CaseIndex:
        from factory.database.sqlite import sqlite_case_index

        return sqlite_case_index

    @property
    def observations(self) -> ObservationReader:
        from factory.database.sqlite import sqlite_export_feed

        return sqlite_export_feed

    @property
    def exports(self) -> ExportFeed:
        from factory.database.sqlite import sqlite_export_feed

        return sqlite_export_feed

    @property
    def diagnostics(self) -> DiagnosticJournal:
        from factory.database.sqlite import sqlite_diagnostic_journal

        return sqlite_diagnostic_journal

    @property
    def retro(self) -> RetroRepository:
        from factory.database.sqlite import sqlite_retro_repository

        return sqlite_retro_repository

    def inspect_processes(
        self, root: Path, process: Process, run_id: str | None = None
    ) -> list[tuple[ProcessRun, str | None]]:
        from factory.database.sqlite.sqlite_process_repository import inspect_processes

        return inspect_processes(root, process, run_id)

    def has_active_workflow(self, factory_root: Path) -> bool:
        """Read-only preflight runs before the factory environment or package exists."""
        import sqlite3

        from factory.database.sqlite.layout import layout_present, preflight_recovery, read_snapshot
        from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA

        def active(db: sqlite3.Connection) -> bool:
            return (
                layout_present(db, SCHEMA, "workflow database")
                and db.execute(
                    "SELECT 1 FROM runs WHERE current=1 AND status='active' UNION ALL SELECT 1 FROM process_runs WHERE closed=0 LIMIT 1"
                ).fetchone()
                is not None
            )

        try:
            state = workflow_database_path(factory_root.parent)
            preflight_recovery(state, SCHEMA, "workflow database", 5)
            if state.is_file() and read_snapshot(state, active, 5):
                return True
            review = review_database_path(factory_root.parent)

            def active_review(db: sqlite3.Connection) -> bool:
                return (
                    layout_present(db, REVIEW_SCHEMA, "Code Review database")
                    and db.execute("SELECT 1 FROM process_runs WHERE closed=0 LIMIT 1").fetchone()
                    is not None
                )

            preflight_recovery(review, REVIEW_SCHEMA, "Code Review database", 5)
            return review.is_file() and read_snapshot(review, active_review, 5)
        except (sqlite3.Error, ValueError) as exc:
            raise RuntimeError(f"Workflow database: {exc}") from exc

    def maintenance_uses(
        self, installation: Installation, components: frozenset[str]
    ) -> tuple[Use, ...]:
        """Inspect installed control and managed stores without creating them."""
        from factory.locations import RuntimeBinding, _check_installation, _project_bindings
        from factory.runtime.workflow_core import require

        _check_installation(installation)
        inventory = installation.projects
        require(not inventory.is_symlink(), f"Unsafe project inventory: {inventory}")
        if not inventory.exists():
            return ()
        _directory_key(inventory)
        result: list[Use] = []
        for binding in _project_bindings(inventory):
            require(
                binding.installation == installation.home,
                f"Project {binding.local_id} belongs to a different installation",
            )
            project = inventory / binding.local_id
            result.extend(_maintenance_store(project, binding.local_id, installation, components))
            managed = project / "runs"
            require(not managed.is_symlink(), f"Unsafe managed inventory: {managed}")
            if managed.exists():
                _directory_key(managed)
                for run in managed.iterdir():
                    _directory_key(run)
                    managed_binding = RuntimeBinding.model_validate_json(
                        _record(run / "binding.json")[2]
                    )
                    require(
                        managed_binding.project == binding and managed_binding.run_id == run.name,
                        f"Managed workspace binding differs: {run}",
                    )
                    result.extend(
                        _maintenance_store(run, binding.local_id, installation, components)
                    )
        return tuple(result)


def _maintenance_store(
    home: Path, project: str, installation: Installation, components: frozenset[str]
) -> list[Use]:
    import sqlite3

    from factory.database.port import Use
    from factory.database.sqlite.layout import layout_present, preflight_snapshot
    from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA
    from factory.maintenance import CORE
    from factory.runtime.workflow_core import Invalid, lock, require

    result: list[Use] = []
    memory = home / "memory"
    require(not memory.is_symlink(), f"Unsafe maintenance inventory: {memory}")
    if not memory.exists():
        return result
    _directory_key(memory)
    host = memory / "host.lock"
    if components & CORE:
        _check_regular_file(host)
        try:
            with lock(host, create=False):
                pass
        except FileNotFoundError:
            pass
        except Invalid as exc:
            if not isinstance(exc.__cause__, BlockingIOError):
                raise
            for component in sorted(components & CORE):
                result.append(
                    Use(
                        project,
                        "Control host",
                        component,
                        "detached host is running",
                        "Let Control finish and exit before retrying.",
                    )
                )
    for name, schema in (("workflow", SCHEMA), ("code-review", REVIEW_SCHEMA)):
        path = checked_sqlite_file(memory / f"{name}.sqlite3")
        if not path.exists():
            require(
                not any(Path(str(path) + suffix).exists() for suffix in SQLITE_SIDECARS),
                f"Missing maintenance store: {path}",
            )
            continue

        def inspect(
            db: sqlite3.Connection, schema: str = schema, path: Path = path, name: str = name
        ) -> list[Use]:
            if not layout_present(db, schema, f"maintenance store {path}"):
                return []
            return _maintenance_rows(
                db, project, installation, components, workflow=name == "workflow"
            )

        try:
            result.extend(preflight_snapshot(path, inspect, 1))
        except (sqlite3.Error, ValueError) as exc:
            raise Invalid(f"Cannot verify maintenance inventory at {path}: {exc}") from exc
    return result


def _maintenance_rows(
    db: Connection,
    project: str,
    installation: Installation,
    components: frozenset[str],
    *,
    workflow: bool,
) -> list[Use]:
    from factory.database.port import Use, process_work
    from factory.database.sqlite import graph_state
    from factory.database.sqlite.sqlite_process_repository import open_processes
    from factory.database.sqlite.sqlite_teacher_job_repository import load_job
    from factory.maintenance import CORE
    from factory.project.profile_io import parse_yaml
    from factory.runtime.contracts import Profile
    from factory.runtime.state_io import parse_state
    from factory.runtime.workflow_config import (
        FactoryConfig,
        expand_profiles,
        validate_installed_settings,
    )
    from factory.runtime.workflow_core import require

    result: list[Use] = []

    def add(record: str, reason: str, depends: set[str]) -> None:
        action = "Reconcile or finish the recorded work, then retry."
        result.extend(Use(project, record, c, reason, action) for c in sorted(components & depends))

    def method_profiles() -> tuple[FactoryConfig, dict[str, Profile], dict[str, str]]:
        path = installation.method / "factory.yaml"
        settings = validate_installed_settings(parse_yaml(_record(path)[2].decode()))
        profiles, defaults = expand_profiles(settings)
        return settings, profiles, defaults

    core = set(CORE)
    for run in open_processes(db):
        # A draft pins the engine and method even without a reserved writer.
        depends = core | ({"ocr"} if run.process == "code-review" else set())
        prefix = "review" if run.process == "code-review" else run.process
        pending = process_work(run)
        reason = f"open {run.process} in {run.state.phase}"
        if pending:
            reason += "; unsettled " + ", ".join(
                f"{item['kind']} {item['operation']} ({item['id']})" for item in pending
            )
        else:
            reason += "; pinned handlers, no recorded reservation"
        action = f"Inspect with factory {prefix} run status --run {run.run_id}."
        result.extend(
            Use(project, run.run_id, c, reason, action) for c in sorted(components & depends)
        )

    if not workflow:
        return result

    legacy = db.execute(
        """SELECT run_id FROM isolated_runs
        WHERE json_type(record, '$.archive') IS NOT NULL
           OR json_type(record, '$.archive_sha256') IS NOT NULL
        LIMIT 1"""
    ).fetchone()
    require(legacy is None, "Unsupported stored run archive format. Select a clean installation.")

    for (key,) in db.execute("SELECT run_id FROM isolated_runs WHERE finished_at IS NULL"):
        dependencies = core | {"ocr"}
        if "acpx" in components:
            settings, profiles, _ = method_profiles()
            if any(
                settings["adapters"][profile["adapter"]]["runner"] == "acpx"
                for profile in profiles.values()
            ):
                dependencies.add("acpx")
        add(key, "unsettled Control request", dependencies)

    for (key,) in db.execute("SELECT run_id FROM runs WHERE current=1 AND status='active'"):
        dependencies = core | {"ocr"}
        if "acpx" in components:
            state = parse_state(graph_state.read(db, key))
            config = state["config"]
            if any(
                config["adapters"][profile["adapter"]]["runner"] == "acpx"
                for profile in config["profiles"].values()
            ):
                dependencies.add("acpx")
        add(key, "active or paused ledger", dependencies)

    for (key,) in db.execute("SELECT id FROM teacher_jobs WHERE done=0"):
        dependencies = set(core)
        if "acpx" in components:
            job = load_job(db, key)
            if job.profile is None:
                settings, profiles, defaults = method_profiles()
                profile = defaults.get("teacher")
                if (
                    profile
                    and settings["adapters"][profiles[profile]["adapter"]]["runner"] == "acpx"
                ):
                    dependencies.add("acpx")
            elif job.profile["adapter"]["runner"] == "acpx":
                dependencies.add("acpx")
        add(key, "unsettled Teacher job", dependencies)
    return result
