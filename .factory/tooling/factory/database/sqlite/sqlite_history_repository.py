"""SQLite terminal inventories and their immutable evidence files."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from factory.database.sqlite import artifacts, graph_documents, graph_records, graph_state
from factory.database.sqlite.adapter import storage_directory, storage_file
from factory.database.sqlite.review_census import census as census
from factory.database.sqlite.sqlite_result_receipt import operational_receipt
from factory.database.sqlite.workflow_db import DATABASE as DATABASE
from factory.database.sqlite.workflow_db import database as database
from factory.database.sqlite.workflow_db import database_path, read_only
from factory.paths import MEMORY as BASE
from factory.runtime.contracts import State
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.state_io import parse_state
from factory.runtime.transport.evidence import file_hash as file_hash
from factory.runtime.transport.evidence import pending_transports as pending_transports
from factory.runtime.transport.evidence import transport_paths as transport_paths
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require


@dataclass(frozen=True)
class Inventory:
    state: State
    seal: str
    descriptors: dict[str, artifacts.Descriptor]
    evidence: graph_state.ClosedRows
    teacher_seed: TeacherJob | None

    @property
    def files(self) -> dict[str, str]:
        return {path: item.sha256 for path, item in self.descriptors.items()}

    @property
    def inventory_digest(self) -> str:
        return graph_identity([item.logical() for item in self.descriptors.values()])

    def verify_artifacts(self, db: sqlite3.Connection) -> dict[tuple[str, str], object]:
        artifacts.verify_manifest(db, self.state["run_id"], self.files)
        keys = {
            (item.kind, item.document_id)
            for item in self.descriptors.values()
            if item.document_id is not None
        }
        return {(kind, key): graph_documents.read(db, kind, key) for kind, key in keys}


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def _sealed_state(
    db: sqlite3.Connection,
    run: str,
) -> tuple[State, str, graph_state.ClosedRows]:
    from factory.runtime.workflow_config import pinned_definitions

    row = db.execute(
        "SELECT sha256,project_id FROM runs WHERE run_id=? AND sha256 IS NOT NULL", (run,)
    ).fetchone()
    if row is None:
        raise FileNotFoundError(run)
    evidence = graph_state.verify_seal(db, run, row[0])
    state = parse_state(graph_state.read(db, run))
    require(state["status"] in {"completed", "cancelled"}, "Invalid terminal inventory")
    require(
        row[1] == state["config"]["_project"]["data"]["id"], "Terminal project identity differs"
    )
    pinned_definitions(state)
    return state, row[0], evidence


def _inventory(db: sqlite3.Connection, run: str) -> Inventory:
    state, seal, evidence = _sealed_state(db, run)
    descriptors = artifacts.closed_descriptors(db, run)
    event = state.get("final_teacher_event")
    key = state.get("teacher_seed_id")
    require(
        (event is not None) == (key is not None) == (state["status"] == "completed"),
        "Missing or unexpected Teacher seed",
    )
    seed = None
    if key is not None:
        raw = graph_documents.read(db, "teacher-seed", key)
        seed = TeacherJob.model_validate_json(json.dumps(raw))
        require(
            seed.kind == "accept"
            and seed.incident == run
            and seed.source == state.get("archive_path")
            and seed.key() == event
            and seed.user_sha256 == digest(seed.user_instructions.encode()),
            "Teacher seed identity mismatch",
        )
    return Inventory(state, seal, descriptors, evidence, seed)


def _working_direct_report(db: sqlite3.Connection, root: Path, run: str) -> bool:
    row = db.execute(
        """SELECT project_id FROM runs WHERE run_id=? AND workspace=? AND origin='direct'
           AND current=1 AND status='active' AND sha256 IS NULL AND project_id IS NOT NULL""",
        (run, str(root.resolve())),
    ).fetchone()
    if row is None:
        return False
    config = graph_records.read(db, run, domain="run", name="config").get(("run", "config"))
    profile = config.get("_project") if isinstance(config, dict) else None
    data = profile.get("data") if isinstance(profile, dict) else None
    return isinstance(data, dict) and data.get("id") == row[0]


def _require_history_access(
    db: sqlite3.Connection, root: Path, run: str, *, working_report: bool = False
) -> None:
    from factory.database.sqlite.adapter import project_store
    from factory.isolated_runs.binding import control_directory, source_binding

    if db.execute("SELECT 1 FROM closed_runs WHERE run_id=?", (run,)).fetchone() is not None:
        return
    installed = project_store(root)
    if installed is not None and installed.run_id is not None:
        if installed.run_id == run:
            return
    elif installed is None and control_directory() is not None:
        binding = source_binding(root)
        if binding is not None and binding.run_id == run:
            return
    elif working_report and _working_direct_report(db, root, run):
        return
    raise FileNotFoundError(run)


@contextmanager
def _open_inventory(root: Path, run: str) -> Iterator[tuple[sqlite3.Connection, Inventory]]:
    if not database_path(root).is_file():
        raise FileNotFoundError(run)
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        _require_history_access(db, root, run)
        yield db, _inventory(db, run)


def inventory(root: Path, run: str) -> Inventory:
    with _open_inventory(root, run) as (_, item):
        return item


@contextmanager
def accepted_inventory(
    root: Path, run: str, project: str, controller: str
) -> Iterator[tuple[sqlite3.Connection, Inventory]]:
    """Bind the accepted Control result and its journal within one read snapshot."""
    with read_only(), database(root, control=True) as db:
        db.execute("BEGIN")
        receipt = operational_receipt(db, run, project)
        require(receipt.owner.controller_id == controller, "Access denied")
        item = _inventory(db, run)
        require(
            receipt.evidence.kind == "journal"
            and receipt.evidence.inventory_digest == item.inventory_digest,
            "Artifact inventory differs from its accepted receipt",
        )
        yield db, item


def check_inventory(root: Path, record: Inventory) -> None:
    with _open_inventory(root, record.state["run_id"]) as (db, item):
        require(
            item.seal == record.seal and item.inventory_digest == record.inventory_digest,
            "Terminal inventory changed",
        )
        item.verify_artifacts(db)


def confirmed_files(
    db: sqlite3.Connection, root: Path, state: State, pending: dict[str, tuple[str, str, str]]
) -> dict[str, str]:
    run = state["run_id"]
    prefix = f"{BASE}/history/{run}"
    folder = storage_directory(root, prefix)
    hashes = dict(db.execute("SELECT path,sha256 FROM artifacts WHERE run_id=?", (run,)))
    names = {f"{BASE}/state/{path.name}" for path in transport_paths(root, state)}

    def failed(exc: OSError) -> None:
        raise exc

    if folder.exists():
        for parent, dirs, files in folder.walk(on_error=failed):
            for entry in dirs:
                storage_directory(
                    root, f"{prefix}/{(parent / entry).relative_to(folder).as_posix()}"
                )
            for entry in files:
                names.add(f"{prefix}/{(parent / entry).relative_to(folder).as_posix()}")
    for name in sorted(names):
        path = storage_file(root, name)
        if not path.exists():
            continue
        if name in hashes:
            require(file_hash(path) == hashes[name], f"Changed working artifact: {name}")
            continue
        if name in pending:
            kind, node, dispatch = pending[name]
            hashes[name] = artifacts.put(
                db, run, artifacts.Artifact(name, kind, path, node, dispatch)
            )
            continue
        kind = "attachment"
        if name.startswith(f"{BASE}/state/"):
            kind = "transport"
        elif path.is_relative_to(folder / "checks"):
            kind = "check-evidence"
        hashes[name] = artifacts.put(db, run, artifacts.Artifact(name, kind, path))
    expected = {
        v["output"]: v["output_hash"]
        for v in state.get("executions", {}).values()
        if "output_hash" in v
    }
    expected.update(state.get("packet_hashes", {}))
    expected.update(state.get("report_hashes", {}))
    for name, sha in expected.items():
        require(hashes.get(name) == sha, f"Missing or altered evidence: {name}")
    return hashes


def current(root: Path) -> State:
    if database_path(root).is_file():
        with database(root) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT run_id,sha256 FROM runs WHERE current=1").fetchone()
            if row is not None:
                run, checksum = row
                if checksum is not None:
                    _require_history_access(db, root, run)
                    return _sealed_state(db, run)[0]
                return parse_state(graph_state.read(db, run))
    raise FileNotFoundError("No current workflow run")


def seal_run(
    db: sqlite3.Connection,
    root: Path,
    state: State,
    usage: object,
    pending: dict[str, tuple[str, str, str]],
) -> None:
    run = state["run_id"]
    require(
        db.execute(
            """UPDATE runs SET status=?,summary=?,revision=?,teacher_seed_id=?
            WHERE run_id=? AND origin=? AND current=1 AND status='active' AND sha256 IS NULL""",
            (
                state["status"],
                state.get("summary"),
                state["revision"],
                state.get("teacher_seed_id"),
                run,
                state["origin"],
            ),
        ).rowcount
        == 1,
        "Run already closed",
    )
    graph_state.write(db, parse_state(state))
    name = f"{BASE}/history/{run}/usage.acpx.json"
    artifacts.put(db, run, artifacts.Artifact(name, "usage", json_bytes(usage)))
    files = confirmed_files(db, root, state, pending)
    artifacts.verify_manifest(db, run, files)
    db.execute(
        """INSERT INTO sealed_artifacts(run_id,path,kind,node_id,dispatch_id,sha256,document_id)
           SELECT run_id,path,kind,node_id,dispatch_id,sha256,document_id
           FROM artifacts WHERE run_id=?""",
        (run,),
    )
    db.execute("UPDATE runs SET sha256=? WHERE run_id=?", (graph_state.seal(db, run), run))


def cleanup_paths(root: Path, state: State) -> list[Path]:
    with _open_inventory(root, state["run_id"]) as (db, record):
        require(record.state == state, "Terminal state differs")
        record.verify_artifacts(db)
    transport = set(transport_paths(root, state))
    folder = storage_directory(root, f"{BASE}/history/{state['run_id']}")
    paths = []
    for name, sha in record.files.items():
        path = storage_file(root, name)
        require(path in transport or path.is_relative_to(folder), "Invalid cleanup ownership")
        if path.exists():
            require(path.is_file() and file_hash(path) == sha, f"Working artifact changed: {name}")
            paths.append(path)
    return paths


def _sealed_member(
    db: sqlite3.Connection, run: str, name: str, seal: str
) -> tuple[str, str, str | None]:
    graph_state.verify_seal(db, run, seal)
    row = db.execute(
        """SELECT s.sha256,s.kind,s.document_id FROM sealed_artifacts s
           JOIN artifacts a USING(run_id,path) WHERE s.run_id=? AND s.path=?
           AND (a.sha256,a.kind,a.node_id,a.dispatch_id,a.document_id)
           IS (s.sha256,s.kind,s.node_id,s.dispatch_id,s.document_id)""",
        (run, name),
    ).fetchone()
    require(row is not None, "Missing or changed historical artifact")
    assert row is not None
    return str(row[0]), str(row[1]), row[2]


def member(root: Path, run: str, name: str) -> bytes:
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run,)).fetchone()
        require(row is not None and row[0] is not None, "Unregistered historical artifact")
        assert row is not None
        _require_history_access(db, root, run)
        checksum, _, _ = _sealed_member(db, run, name, row[0])
        return artifacts.read(db, run, name, checksum)


def listing(root: Path, run: str) -> list[dict[str, object]]:
    require(database_path(root).is_file(), f"Run not found: {run}")
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT sha256 FROM runs WHERE run_id=?", (run,)).fetchone()
        require(row is not None, f"Run not found: {run}")
        assert row is not None
        if row[0] is not None:
            _require_history_access(db, root, run)
            return [
                {
                    "path": item.path,
                    "kind": item.kind,
                    "node_id": item.node_id,
                    "dispatch_id": item.dispatch_id,
                    "sha256": item.sha256,
                    "bytes": item.size,
                }
                for item in _inventory(db, run).descriptors.values()
            ]
        cursor = db.execute(
            """SELECT a.path,a.kind,a.node_id,a.dispatch_id,a.sha256,length(b.body) AS bytes
               FROM artifacts a JOIN artifact_blobs b ON a.sha256=b.sha256
               WHERE a.run_id=? ORDER BY a.path""",
            (run,),
        )
        keys = [col[0] for col in cursor.description]
        return [dict(zip(keys, row, strict=True)) for row in cursor]


def export(root: Path, run: str, name: str, output: Path) -> None:
    with database(root) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT a.sha256,r.sha256 FROM artifacts a JOIN runs r ON a.run_id=r.run_id WHERE a.run_id=? AND a.path=?",
            (run, name),
        ).fetchone()
        require(row is not None, "Unregistered artifact")
        assert row is not None
        if row[1] is not None:
            _require_history_access(db, root, run)
            require(
                _sealed_member(db, run, name, row[1])[0] == row[0],
                "Artifact inventory mismatch",
            )
        export_member(db, run, name, row[0], output)


def export_member(db: sqlite3.Connection, run: str, name: str, checksum: str, output: Path) -> None:
    with NamedTemporaryFile(dir=output.parent, delete=False) as target:
        temporary = Path(target.name)
        try:
            for chunk in artifacts.contents(db, run, name, checksum):
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
            target.close()
            os.link(temporary, output)
        finally:
            target.close()
            temporary.unlink(missing_ok=True)


def rebind(root: Path, record: Inventory) -> None:
    run = record.state["run_id"]
    with database(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO history_bindings VALUES (?,?,?)",
            (run, record.state["workspace"], str(root.resolve())),
        )


def visible(root: Path, run: str, workspace: str) -> bool:
    if str(root) == workspace:
        return True
    with database(root) as db:
        return (
            db.execute(
                "SELECT 1 FROM history_bindings WHERE run_id=? AND source=? AND target=?",
                (run, workspace, str(root)),
            ).fetchone()
            is not None
        )


def archived_state(root: Path, run: str) -> State:
    if not database_path(root).is_file():
        raise FileNotFoundError(run)
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        _require_history_access(db, root, run)
        return _sealed_state(db, run)[0]


def verify_history(root: Path, run: str, *, bind: bool) -> int:
    with _open_inventory(root, run) as (db, record):
        record.verify_artifacts(db)
    if bind:
        rebind(root, record)
    return len(record.files)


def document(root: Path, run: str, name: str, checksum: str, kind: str) -> object:
    with database(root) as db:
        db.execute("BEGIN")
        if db.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND sha256 IS NOT NULL", (run,)
        ).fetchone():
            _require_history_access(db, root, run)
        return document_from_connection(db, run, name, checksum, kind)


def document_from_connection(
    db: sqlite3.Connection, run: str, name: str, checksum: str, kind: str
) -> object:
    row = db.execute(
        "SELECT a.document_id,r.sha256 FROM artifacts a JOIN runs r USING(run_id) WHERE a.run_id=? AND a.path=? AND a.sha256=? AND a.kind=?",
        (run, name, checksum, kind),
    ).fetchone()
    require(row is not None and row[0], "Missing or changed graph document")
    assert row is not None
    if row[1] is not None:
        require(
            _sealed_member(db, run, name, row[1]) == (checksum, kind, row[0]),
            "Graph document inventory mismatch",
        )
    return graph_documents.read(db, kind, row[0])


def evidence_document(
    root: Path, run: str, name: str, checksum: str, kind: str
) -> tuple[bytes, object]:
    with read_only(), database(root) as db:
        db.execute("BEGIN")
        _require_history_access(db, root, run, working_report=kind == "report")
        original = document_from_connection(db, run, name, checksum, kind)
        return artifacts.read(db, run, name, checksum), original


def stored_evidence(root: Path, run: str, name: str, *, allow_loose: bool) -> bytes | None:
    """Return the verified original, or permit a caller to read its active loose file."""
    if not database_path(root).is_file():
        raise Invalid(f"Run not found: {run}")
    with database(root) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT sha256,current FROM runs WHERE run_id=?", (run,)).fetchone()
        require(row is not None, f"Run not found: {run}")
        assert row is not None
        if row[0] is None:
            require(row[1] == 1, "Run is not current")
            ref = db.execute(
                "SELECT sha256 FROM artifacts WHERE run_id=? AND path=?", (run, name)
            ).fetchone()
            if ref:
                return artifacts.read(db, run, name, ref[0])
            require(allow_loose, "Unregistered artifact")
            return None
        _require_history_access(db, root, run)
        checksum, _, _ = _sealed_member(db, run, name, row[0])
        return artifacts.read(db, run, name, checksum)
