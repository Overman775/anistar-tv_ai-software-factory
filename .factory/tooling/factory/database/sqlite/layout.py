"""Create or verify a store's single supported SQLite layout."""

import os
import sqlite3
import stat
import subprocess
import sys
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep

SQLITE_SIDECARS = ("-journal", "-wal", "-shm")
type _StoreFiles = tuple[os.stat_result | None, os.stat_result | None, tuple[bool, ...]]
type _FileWitness = tuple[int, int, int, int, int]
_header_modes: OrderedDict[Path, tuple[_FileWitness, bool]] = OrderedDict()
_header_lock = Lock()


def _objects(db: sqlite3.Connection) -> tuple[tuple[str, str, str], ...]:
    rows = db.execute(
        "SELECT type,name,sql FROM main.sqlite_schema "
        "WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
    )
    return tuple((kind, name, sql) for kind, name, sql in rows)


@cache
def _expected(schema: str) -> tuple[tuple[str, str, str], ...]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(schema)
        return _objects(db)


def layout_present(db: sqlite3.Connection, schema: str, name: str) -> bool:
    objects = _objects(db)
    if db.execute("PRAGMA user_version").fetchone()[0] or (
        objects and objects != _expected(schema)
    ):
        raise sqlite3.DatabaseError(f"Unsupported {name}")
    return bool(objects)


def check_layout(
    db: sqlite3.Connection, schema: str, name: str, *, initialize: bool = False
) -> None:
    if layout_present(db, schema, name):
        return
    if not initialize:
        raise sqlite3.DatabaseError(f"Unsupported {name}")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        if layout_present(db, schema, name):
            return
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


@contextmanager
def _locked_snapshot(path: Path, deadline: float) -> Iterator[sqlite3.Connection]:
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=_remaining(deadline))) as db:
        db.execute("BEGIN")
        yield db


def read_snapshot[T](path: Path, inspect: Callable[[sqlite3.Connection], T], timeout: float) -> T:
    """Read the committed store, recovering only a private copy if SQLite requires replay."""
    return _read_snapshot(path, inspect, monotonic() + timeout)


def _read_snapshot[T](path: Path, inspect: Callable[[sqlite3.Connection], T], deadline: float) -> T:
    try:
        with _locked_snapshot(path, deadline) as db:
            return inspect(db)
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY_ROLLBACK:
            raise
        # SQLite must replay a hot rollback journal even for SELECT. Inspect only a copy.
        with TemporaryDirectory() as tmp:
            copy = Path(tmp) / "store"
            _copy_recovery(path, copy, "-journal", _remaining(deadline))
            with closing(sqlite3.connect(copy, timeout=_remaining(deadline))) as db:
                return inspect(db)


def _check_regular_file(path: Path) -> os.stat_result | None:
    from factory.runtime.workflow_core import require

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe storage file: {path}")
    return info


def _removed_rollback_journal(
    path: Path, journal: Path, parent: os.stat_result, database: os.stat_result
) -> bool:
    """Accept only the exact vanished leaf under the original SQLite authority."""
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(parent, os.fstat(fd)):
            return False
        try:
            os.stat(journal.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            return (
                stat.S_ISREG(current.st_mode)
                and current.st_nlink == 1
                and os.path.samestat(database, current)
                and os.path.samestat(parent, path.parent.lstat())
            )
        return False
    finally:
        os.close(fd)


def _checked_files(path: Path) -> _StoreFiles:
    from factory.runtime.workflow_core import require

    database = _check_regular_file(path)
    parent = path.parent.lstat() if database is not None else None
    require(
        parent is None or stat.S_ISDIR(parent.st_mode), f"Unsafe storage directory: {path.parent}"
    )
    present: list[bool] = []
    for suffix in SQLITE_SIDECARS:
        sidecar = _sidecar(path, suffix)
        if suffix != "-journal" or database is None or parent is None or os.name != "posix":
            present.append(_check_regular_file(sidecar) is not None)
            continue
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            present.append(False)
            continue
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 0
            and _removed_rollback_journal(path, sidecar, parent, database)
        ):
            present.append(False)
            continue
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe storage file: {sidecar}"
        )
        present.append(True)
    return database, parent, tuple(present)


def checked_sqlite_file(path: Path) -> Path:
    """Validate an explicit database and all files SQLite can open beside it."""
    _checked_files(path)
    return path


def _key(info: os.stat_result) -> _FileWitness:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _witness(path: Path) -> _FileWitness | None:
    info = _stat(path)
    return _key(info) if info is not None else None


def _sidecar(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(_sidecar(path, suffix) for suffix in SQLITE_SIDECARS)


class RecoveryReadTimeout(sqlite3.DatabaseError):
    """Inspecting the SQLite recovery files exceeded the supplied time budget."""


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - monotonic())


def _isolated_file_read(path: Path, timeout: float, *args: str) -> bytes:
    # Closing a raw fd for an inode held by SQLite can drop all POSIX locks on
    # that inode in this process, including a different SQLite connection's.
    if timeout <= 0:
        raise RecoveryReadTimeout(f"SQLite file preflight timed out: {path}")
    if os.name == "posix" and not args:
        deadline = monotonic() + timeout
        from factory.database.sqlite import header_reader

        try:
            return header_reader.read(path, deadline)
        except TimeoutError as exc:
            raise RecoveryReadTimeout(f"SQLite file preflight timed out: {path}") from exc
        except OSError as exc:
            raise sqlite3.DatabaseError(
                f"Cannot read SQLite recovery files safely: {path}"
            ) from exc
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                str(Path(__file__).with_name("recovery_files.py")),
                str(path),
                *args,
            ],
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RecoveryReadTimeout(f"SQLite file preflight timed out: {path}") from exc
    if result.returncode != 0:
        raise sqlite3.DatabaseError(f"Cannot read SQLite recovery files safely: {path}")
    return result.stdout


def _copy_recovery(path: Path, copy: Path, suffix: str, timeout: float) -> None:
    originals = (path, _sidecar(path, suffix))
    before = tuple(_witness(source) for source in originals)
    if None in before:
        raise sqlite3.DatabaseError(f"Missing SQLite recovery input: {path}")
    _isolated_file_read(path, timeout, str(copy), suffix)
    if before != tuple(_witness(source) for source in originals):
        raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")


def preflight_snapshot[T](
    path: Path, inspect: Callable[[sqlite3.Connection], T], timeout: float
) -> T:
    """Inspect an installation store before maintenance, preserving its busy locks."""
    deadline = monotonic() + timeout
    journal, wal, shm = _sidecars(path)
    if _stat(wal) is not None or _stat(shm) is not None:
        raise sqlite3.DatabaseError(f"Unsupported WAL storage for maintenance: {path}")
    sources = (path, journal, wal, shm)
    before = tuple(_witness(source) for source in sources)
    header = _isolated_file_read(path, _remaining(deadline))
    if before != tuple(_witness(source) for source in sources):
        raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")
    if _is_wal_header(header):
        raise sqlite3.DatabaseError(f"Unsupported WAL storage for maintenance: {path}")

    def verify(db: sqlite3.Connection) -> T:
        if header and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
            raise sqlite3.DatabaseError(f"Unsupported empty SQLite store for maintenance: {path}")
        return inspect(db)

    return _read_snapshot(path, verify, deadline)


def _is_wal_header(header: bytes) -> bool:
    # SQLite header bytes 18 (write) and 19 (read) encode rollback=1 and WAL=2.
    return header.startswith(b"SQLite format 3\0") and 2 in header[18:20]


def _require_compatible_sidecars(path: Path, present: tuple[bool, ...]) -> None:
    rollback, wal, shm = present
    if (rollback and (wal or shm)) or (shm and not wal):
        raise sqlite3.DatabaseError(f"Conflicting SQLite sidecars: {path}")


def _confirm_authority(
    path: Path,
    database: os.stat_result,
    parent: os.stat_result,
    *,
    wal_expected: bool,
    files: _StoreFiles | None = None,
) -> bool:
    current, directory, sidecars = _checked_files(path) if files is None else files
    rollback, wal, shm = sidecars
    if (
        directory is None
        or not os.path.samestat(parent, directory)
        or current is None
        or not os.path.samestat(database, current)
        or not wal_expected
        and (wal or shm)
    ):
        raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")
    _require_compatible_sidecars(path, sidecars)
    return rollback


@contextmanager
def _quiet_wal_snapshot(
    path: Path, database: os.stat_result, parent: os.stat_result, deadline: float
) -> Iterator[sqlite3.Connection]:
    def confirm() -> None:
        if _confirm_authority(path, database, parent, wal_expected=False):
            raise sqlite3.DatabaseError(f"Conflicting SQLite sidecars: {path}")
        if _witness(path) != _key(database):
            raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")

    confirm()
    with TemporaryDirectory() as tmp:
        copy = Path(tmp) / "store"
        _isolated_file_read(path, _remaining(deadline), str(copy))
        confirm()
        with copy.open("rb") as source:
            if not _is_wal_header(source.read(20)):
                raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")
        with _locked_snapshot(copy, deadline) as db:
            yield db
        confirm()


def _wal_header(path: Path, deadline: float) -> bool:
    witness = _witness(path)
    if witness is None:
        raise sqlite3.DatabaseError(f"Storage changed during preflight: {path}")
    with _header_lock:
        cached = _header_modes.get(path)
        if cached is not None and cached[0] == witness:
            _header_modes.move_to_end(path)
            return cached[1]
    wal = _is_wal_header(_isolated_file_read(path, _remaining(deadline)))
    # Only reuse the file mode classification. Verify the layout on every open.
    if witness == _witness(path):
        with _header_lock:
            _header_modes[path] = (witness, wal)
            _header_modes.move_to_end(path)
            if len(_header_modes) > 128:
                _header_modes.popitem(last=False)
    return wal


def _after_first_journal(path: Path) -> _StoreFiles:
    files = _checked_files(path)
    database, parent, sidecars = files
    if database is not None and database.st_size == 0 and not any(sidecars):
        # COMMIT can land between the main and journal stats. Confirm the same
        # store after journal removal before accepting an empty rollback.
        assert parent is not None
        files = _checked_files(path)
        _confirm_authority(path, database, parent, wal_expected=False, files=files)
    return files


def _publication_files(path: Path, deadline: float | None = None) -> _StoreFiles:
    files = _checked_files(path)
    if files[0] is None and files[2] == (True, False, False):
        # A first writer can create both files between the main and sidecar stats.
        files = _after_first_journal(path)
    database, parent, sidecars = files
    # Initial DDL leaves a zero-byte main file and a rollback journal until commit.
    # A read lock can still see an empty schema. Never take a write lock before
    # preflight, which could recover an orphaned journal on the original store.
    while (
        deadline is not None
        and database is not None
        and database.st_size == 0
        and sidecars == (True, False, False)
    ):
        assert parent is not None
        remaining = _remaining(deadline)
        if not remaining:
            break
        sleep(min(0.005, remaining))
        files = _after_first_journal(path)
        _confirm_authority(path, database, parent, wal_expected=False, files=files)
        database, parent, sidecars = files
    return files


def preflight_recovery(
    path: Path, schema: str, name: str, timeout: float, *, header_timeout: float | None = None
) -> None:
    """Check the layout, with a separate header budget when requested."""
    started = monotonic()
    deadline = started + timeout
    header_deadline = deadline if header_timeout is None else started + header_timeout
    with _preflight_recovery(
        path,
        schema,
        name,
        deadline,
        _publication_files(path, deadline),
        header_deadline=header_deadline,
    ):
        pass


@contextmanager
def _preflight_recovery(
    path: Path,
    schema: str,
    name: str,
    deadline: float,
    files: _StoreFiles,
    *,
    initial_observation: bool = False,
    header_deadline: float | None = None,
) -> Iterator[tuple[sqlite3.Connection | None, bool]]:
    """Verify the layout and retain the quiet WAL snapshot for callers that need it."""
    header_deadline = deadline if header_deadline is None else header_deadline
    database, parent, sidecars = files
    rollback, writes, shared = sidecars
    if database is None or database.st_size == 0:
        if initial_observation and database is not None and not writes and not shared:
            assert parent is not None
            _confirm_authority(path, database, parent, wal_expected=False)
            yield None, True
            return
        if any(sidecars):
            raise sqlite3.DatabaseError(f"Missing SQLite database for sidecar: {path}")
        yield None, False
        return
    assert parent is not None
    _require_compatible_sidecars(path, sidecars)

    def inspect(db: sqlite3.Connection) -> None:
        check_layout(db, schema, name)

    if writes:
        with TemporaryDirectory() as tmp:
            copy = Path(tmp) / "store"
            _copy_recovery(path, copy, "-wal", _remaining(deadline))
            _read_snapshot(copy, inspect, deadline)
    elif _wal_header(path, header_deadline):
        if rollback:
            raise sqlite3.DatabaseError(f"Conflicting SQLite sidecars: {path}")
        with _quiet_wal_snapshot(path, database, parent, deadline) as db:
            inspect(db)
            yield db, False
        return
    else:
        _confirm_authority(path, database, parent, wal_expected=False)
        _read_snapshot(path, inspect, deadline)
    if _confirm_authority(path, database, parent, wal_expected=writes) and not rollback:
        if _wal_header(path, header_deadline):
            raise sqlite3.DatabaseError(f"Conflicting SQLite sidecars: {path}")
        _confirm_authority(path, database, parent, wal_expected=False)
    yield None, False


@contextmanager
def observation_snapshot(
    path: Path, schema: str, name: str, timeout: float, *, initial: bool
) -> Iterator[sqlite3.Connection | None]:
    """Open one committed snapshot, including the interval before first publication."""
    deadline = monotonic() + timeout
    files = _publication_files(path) if initial else _checked_files(path)
    database, parent, sidecars = files
    with _preflight_recovery(path, schema, name, deadline, files, initial_observation=initial) as (
        private,
        unpublished,
    ):
        if private is not None or database is None:
            yield private
            return
        assert parent is not None
        with _locked_snapshot(path, deadline) as db:
            if layout_present(db, schema, name):
                yield db
            elif unpublished and db.execute("PRAGMA page_count").fetchone() == (0,):
                yield None
            else:
                raise sqlite3.DatabaseError(f"Unsupported {name}")
        _confirm_authority(path, database, parent, wal_expected=sidecars[1])
