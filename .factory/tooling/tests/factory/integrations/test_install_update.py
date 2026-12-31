"""Exercise update through independent installed launchers and interrupt real swaps."""

import hashlib
import json
import os
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.layout import check_layout
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA, SCHEMA
from factory.install_source import prepare_install_source
from factory.integrations import visibility
from factory.integrations.contracts import load_card
from factory.integrations.graphify import launcher_path, shared_python_path, skill_directory
from factory.isolated_runs.contracts import Request, Run
from factory.locations import Installation, resolve_project
from factory.paths import TOOLS
from factory.processes import engine
from factory.project.profile_io import use_project_locations
from tests.factory.integrations.test_install_home import download as download
from tests.factory.integrations.test_install_home import execute
from tests.factory.integrations.test_install_home import offline as offline
from tests.factory.project.test_initialize import _approve, _init, _revision
from tests.factory.test_locations import git

pytestmark = pytest.mark.level("integration")

INJECT = """
if __name__ == "__main__" and sys.argv[1:2] == ["_update_install"]:
    _replace = os.replace
    _rename = os.rename

    def interrupt(operation, source, destination, *args, **kwargs):
        if not isinstance(destination, int):
            path = Path(destination)
            boundary = os.environ.get("FACTORY_TEST_BOUNDARY")
            side = os.environ.get("FACTORY_TEST_SIDE")
            if boundary and path.name == boundary and Path(source).name == (
                "new-venv" if boundary == ".venv" else boundary
            ):
                if side == "before":
                    os.kill(os.getpid(), 9)
                operation(source, destination, *args, **kwargs)
                os.kill(os.getpid(), 9)
        return operation(source, destination, *args, **kwargs)

    os.replace = lambda a, b, *args, **kw: interrupt(_replace, a, b, *args, **kw)
    os.rename = lambda a, b, *args, **kw: interrupt(_rename, a, b, *args, **kw)
"""


def _copy_source(root: Path) -> Path:
    source = root / "source"
    with prepare_install_source(
        {"kind": "local", "path": str(TOOLS.parent.parent)},
        destination=root / "unused",
        scratch=root,
    ) as staged:
        shutil.copytree(staged.root, source)
    for host in (".agents", ".claude"):
        shutil.rmtree(source / host, ignore_errors=True)
    (source / "lessons").mkdir(exist_ok=True)
    (source / "lessons/.gitkeep").touch()
    return source


def _execute(factory: Path, env: dict[str, str], *args: str, passes: bool = True) -> Any:
    response, _ = execute(factory, env, *args, passes=passes)
    return response["result" if passes else "error"]


def _project(parent: Path, factory: Path, env: dict[str, str]) -> Path:
    parent.mkdir()
    git(parent, "init", "-q", "-b", "main")
    (parent / "README.md").write_text("Fixture\n")
    _revision(parent)
    _init(factory, env, parent, "--id", parent.name.lower())
    _revision(parent)
    assert _approve(factory, env, parent)["status"] == "ready"
    return parent


def _snapshot(paths: list[Path]) -> dict[Path, tuple[int, bytes]]:
    return {
        path: (
            path.lstat().st_ino,
            os.fsencode(path.readlink()) if path.is_symlink() else path.read_bytes(),
        )
        for path in paths
    }


def _graphify(binding: Installation, projects: tuple[Path, ...]) -> None:
    target = binding.home.directory / "integrations/graphify/installed"
    skill = skill_directory(target)
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Fixture Graphify")
    method = binding.method / "integrations/graphify"
    hook = runpy.run_path(str(method / "hooks/bind_skill.py"))
    hook["write_project_env"](target, target)
    for program in (launcher_path(target), shared_python_path(target)):
        program.parent.mkdir(exist_ok=True)
        program.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD"\n')
        program.chmod(0o755)
    card = load_card(method / "integration.yaml")
    for root in projects:
        project = resolve_project(binding, root)
        assert project is not None
        with use_project_locations(project):
            assert visibility.sync(root, "graphify", card, skill)["visible"] is True


def _graphify_cwd(root: Path, link: Path, env: dict[str, str]) -> str:
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            '. "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" && "$GRAPHIFY_CLI"',
        ],
        cwd=root,
        env={**env, "GRAPHIFY_SKILL_FILE": str(link / "SKILL.md")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_update_destinations_and_project_continuity(
    offline: tuple[Path, Path, dict[str, str], Path],
) -> None:
    _, home, env, asset = offline
    source = _copy_source(home.parent)
    launcher = source / ".factory/tooling/bin/cli"
    _execute(launcher, env, "install", "--ocr-asset", str(asset))
    target = home / ".factory"
    factory = target / "bin/factory"
    a, b = [_project(home.parent / name, factory, env) for name in ("Alpha", "Beta")]
    binding = Installation.installed(target, cli_file=target / "engine/factory/cli.py")
    _graphify(binding, (a, b))
    paths = [target / "factories/current/factory.yaml"]
    links = [root / ".agents/skills/factory-implement" for root in (a, b)]
    paths.extend(links)
    graphify_links = [root / ".agents/skills/graphify" for root in (a, b)]
    paths.extend(graphify_links)
    for root in (a, b):
        locations = resolve_project(binding, root)
        assert locations is not None
        project = locations.control_state
        paths.extend(
            project / name
            for name in (
                "binding.json",
                "project-trust.json",
                "skill-links.json",
                "integration-graphify-skill-links.json",
            )
        )
        memory = project / "memory"
        memory.mkdir(exist_ok=True)
        lesson = memory / "lesson.md"
        lesson.write_text(f"Locally retained {root.name}")
        paths.append(lesson)
        log = memory / "log.txt"
        log.write_text(f"History of {root.name}")
        paths.append(log)
        db = memory / "fixture-state.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE state (value)")
            conn.execute("INSERT INTO state VALUES (?)", (root.name,))
        paths.append(db)
    route = target / "factories/current/workflow/router.md"
    source_route = source / ".factory/workflow/router.md"
    initial = route.read_bytes()
    source_route.write_bytes(initial + b"\nfirst change\n")
    preview = _execute(factory, env, "update", "--preview")
    assert route.read_bytes() == initial
    source_route.write_bytes(initial + b"\nsecond change\n")
    error = _execute(factory, env, "update", "--expect", preview["preview_sha256"], passes=False)
    assert "preview is stale" in error["message"]
    assert route.read_bytes() == initial

    second = resolve_project(binding, b)
    assert second is not None
    with use_project_store(second):
        process = engine.start(b, "planning", "Fixture active", {}, binding.method / "graphs")
        error = _execute(factory, env, "update", passes=False)
        assert process.run_id in error["message"]
        # This synthetic process is finished by the fixture. Retain its actual SQLite history.
    database = second.control_state / "memory/workflow.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE process_runs SET closed=1 WHERE run_id=?", (process.run_id,))
    paths.append(database)
    preserved = _snapshot(paths)

    updated = _execute(factory, env, "update")
    assert updated["status"] == "updated"
    assert route.read_bytes() == source_route.read_bytes()
    assert _execute(factory, env, "update")["status"] == "already current"
    for root, link in zip((a, b), links, strict=True):
        assert _init(factory, env, root, "--preview")["status"] == "preview"
        assert (link / "SKILL.md").is_file()
    for root, link in zip((a, b), graphify_links, strict=True):
        assert _graphify_cwd(root, link, env) == str(root)
    assert _snapshot(paths) == preserved

    # The other project has a current workflow. Introducing even a quiet old
    # Review database in the selected installation must block preview and apply.
    foreign_review = database.with_name("code-review.sqlite3")
    with closing(sqlite3.connect(foreign_review)) as conn, conn:
        conn.execute("CREATE TABLE old_review (value TEXT)")
        conn.execute("INSERT INTO old_review VALUES ('original')")
    source_route.write_bytes(source_route.read_bytes() + b"\nblocked update\n")

    def check_denial(message: str, files: list[Path]) -> None:
        protected = [*paths, route, target / "installation.json", *files]
        before = _snapshot(protected)
        inventory = set(database.parent.iterdir())
        for flags in (("--preview",), ()):
            error = _execute(factory, env, "update", *flags, passes=False)
            assert message in error["message"]
            assert _snapshot(protected) == before
            assert set(database.parent.iterdir()) == inventory
            assert not (target / ".update.pending").exists()

    check_denial("Unsupported maintenance store", [foreign_review])
    foreign_review.unlink()

    # A separate writer retains the real WAL lock while this process snapshots
    # the fixture. Opening and closing raw file descriptors in the writer would
    # release its POSIX SQLite locks.
    with closing(sqlite3.connect(foreign_review)) as conn, conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        check_layout(conn, REVIEW_SCHEMA, "fixture", initialize=True)
    old_wal = foreign_review.with_suffix(".sqlite3-wal")
    old_shm = foreign_review.with_suffix(".sqlite3-shm")
    hold_wal = """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as writer:
    writer.execute('PRAGMA locking_mode=EXCLUSIVE')
    writer.execute('BEGIN IMMEDIATE')
    writer.execute("INSERT INTO graph_documents(id,kind,payload) VALUES('busy','fixture','{}')")
    print('ready', flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", hold_wal, str(foreign_review)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        assert writer.stdin is not None and writer.stdout is not None
        try:
            assert writer.stdout.readline().strip() == "ready"
            assert old_wal.is_file() and not old_shm.exists()
            with (
                closing(
                    sqlite3.connect(foreign_review.as_uri() + "?mode=ro", uri=True, timeout=0.05)
                ) as reader,
                pytest.raises(sqlite3.OperationalError, match="database is locked"),
            ):
                reader.execute("SELECT count(*) FROM graph_documents").fetchone()
            check_denial("Unsupported WAL storage for maintenance", [foreign_review, old_wal])
            assert writer.poll() is None
        finally:
            writer.stdin.close()
            assert writer.wait(timeout=10) == 0
    assert not old_wal.exists() and not old_shm.exists()
    check_denial("Unsupported WAL storage for maintenance", [foreign_review])
    foreign_review.unlink()
    old_shm.write_bytes(b"orphaned SQLite sidecar")
    check_denial("Missing maintenance store", [old_shm])
    old_shm.unlink()

    # A row from before cutover is incompatible even if the surrounding SQL
    # already has the new DDL. A JSON null is still an obsolete field.
    old_id = "run-10abcdef2345"
    definition = (binding.method / "graphs/isolated-run.yaml").read_text()
    old_request = Request(key="old-format", task="legacy fixture", mode="worktree")
    row = Run(
        id=old_id,
        request=old_request,
        definition=definition,
        definition_sha256=hashlib.sha256(definition.encode()).hexdigest(),
        config_path=".factory/factory.yaml",
        mode="worktree",
        stage="finalize",
        created_at=1.0,
        finished_at=2.0,
    ).model_dump(mode="json")
    row["archive"] = None
    first = resolve_project(binding, a)
    assert first is not None
    old_registry = first.control_state / "memory/workflow.sqlite3"
    assert not old_registry.exists()
    with closing(sqlite3.connect(old_registry)) as conn, conn:
        check_layout(conn, SCHEMA, "fixture", initialize=True)
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute(
            "INSERT INTO isolated_runs(run_id,request_key,record) VALUES(?,?,?)",
            (old_id, old_request.key, json.dumps(row)),
        )
    before_denial = _snapshot([*paths, route, target / "installation.json", old_registry])
    assert (
        "Unsupported stored run archive format"
        in _execute(factory, env, "update", "--preview", passes=False)["message"]
    )
    assert _snapshot(list(before_denial)) == before_denial
    old_registry.unlink()

    receipt = target / "installation.json"
    owned = json.loads(receipt.read_bytes())["files"]
    protected = sorted(
        {receipt, *(target / name for name in owned), *paths} - set(links + graphify_links)
    )
    before_denial = _snapshot(protected)
    target_entries = set(target.iterdir())
    original_owner = a.with_name("alpha-original")
    a.rename(original_owner)
    for replaced in (False, True):
        if replaced:
            shutil.copytree(original_owner, a, symlinks=True)
        for flags in (("--preview",), ()):
            error = _execute(factory, env, "update", *flags, passes=False)
            assert "Project checkout binding changed" in error["message"]
            assert _snapshot(protected) == before_denial
            assert set(target.iterdir()) == target_entries
            assert not (target / ".update.pending").exists()
    a.rename(a.with_name("alpha-disowned-fixture"))
    original_owner.rename(a)
    assert _execute(factory, env, "update", "--preview")["status"] == "preview"
    assert _execute(factory, env, "update")["status"] == "updated"
    assert route.read_bytes() == source_route.read_bytes()
    assert _snapshot(paths) == preserved

    # Existing project links must remain usable when a candidate removes their target.
    skill = source / ".factory/skills/factory-implement/SKILL.md"
    original_skill = skill.read_bytes()
    skill.unlink()
    before = _execute(factory, env, "doctor")
    error = _execute(factory, env, "update", passes=False)
    assert "factory-implement" in error["message"]
    assert _execute(factory, env, "doctor") == before
    assert all((link / "SKILL.md").read_bytes() == original_skill for link in links)
    assert _snapshot(paths) == preserved
    skill.write_bytes(original_skill)

    # Both Git transport and an independent destination use disposable paths.
    git(source, "init", "-q", "-b", "main")
    _revision(source)
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        env=env,
        text=True,
    ).strip()
    git_source = f"{source}@{commit}"
    candidate = home / "candidate"
    preview = _execute(factory, env, "update", "--to", str(candidate), "--preview")
    assert not candidate.exists()
    _execute(factory, env, "update", "--to", str(candidate), "--expect", preview["preview_sha256"])
    assert list((candidate / "projects").iterdir()) == []
    source_route.write_bytes(initial + b"\nthird change\n")
    _execute(factory, env, "update", "--from", str(source))
    candidate_route = candidate / "factories/current/workflow/router.md"
    previous = candidate_route.read_bytes()
    assert previous != route.read_bytes()
    result = _execute(factory, env, "update", "--from", git_source, "--to", str(candidate))
    assert result["source"]["revision"] == commit
    assert candidate_route.read_bytes() == previous
    assert _execute(candidate / "bin/factory", env, "doctor")["home"] == str(candidate)
    assert (target / "factories/current/factory.yaml").read_bytes() == preserved[paths[0]][1]
    assert route.read_bytes() == source_route.read_bytes()
    source_route.write_bytes(b"later local work\n")
    assert route.read_bytes() != source_route.read_bytes()

    route.write_bytes(b"owner change\n")
    refused = _execute(factory, env, "update", passes=False)
    assert "differs from the installation receipt" in refused["message"]
    assert route.read_bytes() == b"owner change\n"


def test_real_rollback_across_engine_and_environment_switch(
    offline: tuple[Path, Path, dict[str, str], Path],
) -> None:
    _, home, env, asset = offline
    source = _copy_source(home.parent)
    bootstrap = source / ".factory/tooling/bootstrap.py"
    start = bootstrap.read_text()
    bootstrap.write_text(
        start.replace(
            'if __name__ == "__main__":\n    with _startup_lease:',
            INJECT + '\nif __name__ == "__main__":\n    with _startup_lease:',
        )
    )
    _execute(source / ".factory/tooling/bin/cli", env, "install", "--ocr-asset", str(asset))
    target = home / ".factory"
    factory = target / "bin/factory"
    initial = _execute(factory, env, "doctor")
    receipt = target / "installation.json"
    owned = json.loads(receipt.read_bytes())["files"]
    original = {name: hashlib.sha256((target / name).read_bytes()).hexdigest() for name in owned}
    environment = (target / ".venv").stat().st_ino

    for boundary in ("bootstrap.py", ".venv"):
        for side in ("before", "after"):
            bootstrap.write_text(bootstrap.read_text() + f"\n# {boundary} {side}\n")
            requirements = source / ".factory/tooling/requirements.txt"
            requirements.write_text(requirements.read_text() + f"\n# {side}\n")
            interrupted = subprocess.run(
                [str(factory), "update", "--json"],
                cwd=home,
                env={**env, "FACTORY_TEST_BOUNDARY": boundary, "FACTORY_TEST_SIDE": side},
                capture_output=True,
                timeout=60,
                check=False,
            )
            assert interrupted.returncode != 0
            assert interrupted.stdout == b"", interrupted.stdout
            assert (target / ".update.pending").is_dir()
            assert _execute(factory, env, "doctor") == initial
            assert not (target / ".update.pending").exists()
            assert (target / ".venv").stat().st_ino == environment
            assert all(
                hashlib.sha256((target / name).read_bytes()).hexdigest() == sha
                for name, sha in original.items()
            )

    # Doctor must exercise every parser before committing the update, including cold routes.
    leaf = source / ".factory/tooling/factory/github/fetch_recent_notes.py"
    original_leaf = leaf.read_text()
    leaf.write_text(
        original_leaf.replace("    return parser", "    raise ValueError('broken command parser')")
    )
    error = _execute(factory, env, "update", passes=False)
    assert "broken command parser" in error["message"]
    assert _execute(factory, env, "doctor") == initial
    assert (target / ".venv").stat().st_ino == environment
    leaf.write_text(original_leaf)

    bootstrap.write_text(start + "\nraise RuntimeError('broken candidate')\n")
    # The failure occurs in the freshly selected runtime, after the candidate swaps.
    cli = source / ".factory/tooling/factory/cli.py"
    cli.write_text("raise RuntimeError('broken candidate entry point')\n")
    error = _execute(factory, env, "update", passes=False)
    assert "broken candidate" in error["message"]
    assert _execute(factory, env, "doctor") == initial
    assert (target / ".venv").stat().st_ino == environment


def test_recovery_keeps_the_live_candidate_doctor_leased(
    offline: tuple[Path, Path, dict[str, str], Path],
) -> None:
    _, home, env, asset = offline
    source = _copy_source(home.parent)
    _execute(source / ".factory/tooling/bin/cli", env, "install", "--ocr-asset", str(asset))
    target = home / ".factory"
    factory = target / "bin/factory"
    initial = _execute(factory, env, "doctor")
    cli = source / ".factory/tooling/factory/cli.py"
    original = cli.read_text()
    marker = home / "candidate-doctor"
    release = home / "release-doctor"
    check = "        return diagnose(installation, as_json=args.json)"
    assert check in original
    cli.write_text(
        original.replace(
            check,
            """
        import os
        import time

        marker = installation.home.directory.parent / "candidate-doctor"
        pending = marker.with_suffix(".tmp")
        pending.write_text(f"{os.getpid()} {os.getppid()}")
        pending.rename(marker)
        while not (marker.parent / "release-doctor").exists():
            time.sleep(.05)
"""
            + check,
        )
    )
    with subprocess.Popen(
        [str(factory), "update", "--json"],
        cwd=home,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as update:
        try:
            deadline = time.monotonic() + 60
            while not marker.is_file() and update.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker.is_file(), update.poll()
            child, updater = map(int, marker.read_text().split())
            os.kill(updater, signal.SIGKILL)
            assert update.wait(timeout=10) != 0
            os.kill(child, 0)
            blocked = _execute(factory, env, "doctor", passes=False)
            assert "activation is in progress" in blocked["message"]
            assert (target / ".update.pending").is_dir()
            assert (target / "engine/factory/cli.py").read_bytes() == cli.read_bytes()
        finally:
            release.touch()
            if update.poll() is None:
                update.kill()
                update.wait(timeout=10)

    deadline = time.monotonic() + 10
    while True:
        recovered = subprocess.run(
            [str(factory), "doctor", "--json"],
            cwd=home,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if recovered.returncode == 0:
            assert json.loads(recovered.stdout)["result"] == initial
            break
        assert "activation is in progress" in recovered.stdout, recovered.stderr
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert not (target / ".update.pending").exists()
    assert (target / "engine/factory/cli.py").read_text() == original
