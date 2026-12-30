"""Catalog ownership and case retrieval through the bound Local command."""

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from factory.database.sqlite import workflow_db
from factory.database.sqlite.adapter import use_project_store, workflow_database_path
from factory.database.sqlite.isolated_run_history import project_journal
from factory.locations import ProjectLocations, attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.runtime import lessons, teacher
from factory.runtime.knowledge.case_search import verified_case
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime.test_project_store import checkout
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git, make_installation


def card(folder: Path, scope: str, name: str, action: str) -> Path:
    path = folder / f"{name}.md"
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: {name}\nscope: {scope}\ntitle: Alignment\n"
        f"applies_when: During setup\nobserved: Drift\nnotes: bluebird\n---\n{action}\n",
        encoding="utf-8",
    )
    return path


def search(locations: ProjectLocations, query: str, *args: str) -> tuple[list[Any], str]:
    root = locations.workspace.root.directory
    with use_project_store(locations):
        result = invoke_cli(["lessons", "search", query, *args], cwd=root)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout), result.stderr


def rows(cache: Path) -> list[tuple[int, str, str]]:
    with closing(sqlite3.connect(cache.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT file_id, path, revision FROM lesson_files ORDER BY file_id"
        ).fetchall()


@pytest.mark.level("integration")
def test_both_catalogs_refresh_one_project_projection(tmp_path: Path) -> None:
    source, a, b = (tmp_path / name for name in ("source", "a", "b"))
    for root in (source, a, b):
        root.mkdir()
        checkout(root)
    installation = make_installation(tmp_path / "factory")
    attached_a = attach_project(installation, a)
    attached_b = attach_project(installation, b)
    project = card(a / ".factory/lessons", "project", "align-project", "Use a sapphire gauge")
    method = card(installation.method / "lessons", "factory", "align-common", "Set a sapphire shim")
    card(
        source / ".factory/memory/lessons/project",
        "project",
        "align-project",
        "Use a sapphire gauge",
    )
    card(
        source / ".factory/memory/lessons/factory", "factory", "align-common", "Set a sapphire shim"
    )

    git(a, "add", ".factory/lessons")
    git(a, "commit", "-qm", "Project lesson")
    old = lessons.search_lessons(source, "sapphire")
    initial, _ = search(attached_a, "sapphire")
    assert [(hit["id"], hit["revision"]) for hit in initial] == [(m.id, m.revision) for m in old]
    assert {hit["scope"]: hit["path"] for hit in initial} == {
        "factory": "lessons/align-common.md",
        "project": ".factory/lessons/align-project.md",
    }
    assert [hit["id"] for hit in search(attached_b, "sapphire")[0]] == ["align-common"]
    assert search(attached_a, "bluebird")[0] == []
    cache = attached_a.state_home / "memory/cache/lessons.sqlite3"
    original = rows(cache)
    assert not (a / ".factory/memory").exists()

    card(project.parent, "project", "align-project", "Use an emerald gauge")
    git(a, "add", ".factory/lessons")
    git(a, "commit", "-qm", "Improve project lesson")
    assert [hit["id"] for hit in search(attached_a, "emerald")[0]] == ["align-project"]
    assert search(attached_b, "emerald")[0] == []
    assert rows(cache)[0] == original[0]

    card(method.parent, "factory", "align-common", "Set an emerald shim")
    revised, _ = search(attached_a, "emerald")
    assert len(revised) == 2
    assert [hit["id"] for hit in search(attached_b, "emerald")[0]] == ["align-common"]
    assert rows(cache)[1][0] == original[1][0]
    cache.unlink()
    assert search(attached_a, "emerald")[0] == revised

    project.unlink()
    method.write_text(method.read_text().replace("---\nSet", "replaced_by: other\n---\nSet"))
    card(method.parent, "factory", "other", "Use a cypress pin")
    assert search(attached_a, "emerald")[0] == []
    assert len(rows(cache)) == 2
    assert [hit["id"] for hit in search(attached_a, "cypress")[0]] == ["other"]
    assert search(attached_b, "emerald")[0] == []

    project = card(project.parent, "project", "align-project", "Use an emerald gauge")
    card(method.parent, "factory", "align-common", "Set an emerald shim")
    [common, private] = sorted(search(attached_a, "emerald")[0], key=lambda hit: hit["scope"])
    assert common["scope"] == "factory"
    assert private["scope"] == "project"
    before = rows(cache)
    method.unlink()
    project.write_text("bad Markdown")
    with use_project_store(attached_a), pytest.raises(Invalid, match="front matter"):
        lessons.search_lessons(a, "emerald")
    assert rows(cache) == before

    project = card(project.parent, "project", "align-common", "Conflicting project card")
    method = card(method.parent, "factory", "align-common", "Original method card")
    with use_project_store(attached_a):
        with pytest.raises(Invalid, match="Duplicate lesson ID"):
            lessons.search_lessons(a, "emerald")
        with pytest.raises(Invalid, match="Duplicate lesson ID"):
            lessons.lookup(a, "align-common")
    assert rows(cache) == before
    assert project.is_file() and method.is_file()

    moved = installation.method.with_name("moved")
    with use_project_store(attached_a):
        installation.method.rename(moved)
        with pytest.raises(Invalid, match="Storage authority changed"):
            lessons.search_lessons(a, "emerald")
    with pytest.raises(Invalid, match="Storage authority changed"), use_project_store(attached_a):
        pytest.fail("The moved catalog owner was bound")
    assert rows(cache) == before


@pytest.mark.level("integration")
def test_bound_history_is_opt_in_and_reuse_is_exact(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    project = WorkflowFixture(request.addfinalizer)
    a = project.root
    b = tmp_path / "b"
    b.mkdir()
    checkout(a)
    checkout(b)
    installation = make_installation(tmp_path / "factory", package=True)
    attached_a = attach_project(installation, a)
    attached_b = attach_project(installation, b)
    author = "write-label"
    run = project.init()["run_id"]
    project.start(author)
    project.ledger.finish(author, project.report(author, evidence="Inspect the lapis spindle"))
    assert project.verify()["outcome"] == "PASS"
    project.ledger.accept("accept-label")
    project.ledger.archive("completed", "Fixture verified")
    project.ledger.clean()
    archive = workflow_database_path(a)
    with use_project_store(attached_a):
        project_journal(a, archive, run, "main")

    runtime = bind_runtime(attached_a, a, "run-0123456789ab")
    with use_project_store(attached_a), workflow_db.database(a) as db:
        assert db.execute("SELECT count(*) FROM case_index_state").fetchone() == (0,)
    assert search(runtime, "lapis spindle")[0] == []
    with use_project_store(attached_a), workflow_db.database(a) as db:
        assert db.execute("SELECT count(*) FROM case_index_state").fetchone() == (0,)
    assert search(attached_b, "lapis spindle", "--include-history")[0] == []
    worktree = tmp_path / "linked"
    git(a, "worktree", "add", "-qb", "managed", str(worktree))
    linked = bind_runtime(attached_a, worktree, "run-0123456789ac")
    [case], stderr = search(linked, "lapis spindle", "--include-history")
    assert search(runtime, "lapis spindle", "--include-history")[0] == [case]
    assert not stderr
    assert case["run_id"] == run
    assert case["source_type"] == "case"
    ref = case["report_ref"]
    with use_project_store(attached_b), pytest.raises(FileNotFoundError):
        verified_case(b, ref)

    method = card(installation.method / "lessons", "factory", "stylus", "Use a bronze gauge")
    with use_project_store(runtime):
        active = project.init()["run_id"]
        project.start(author)
        dispatch = project.ledger.read()["nodes"][author]["dispatch_id"]
        assert search(runtime, "bronze", "--run", active, "--dispatch", dispatch)[0]
        method.write_text(method.read_text().replace("bronze", "ivory"))
        assert search(runtime, "bronze", "--run", active, "--dispatch", dispatch)[0] == []
        assert search(runtime, "ivory", "--run", active, "--dispatch", "stale")[0]
        with workflow_db.database(a) as db:
            evidence = db.execute(
                """SELECT s.status, e.catalog_sha256 FROM lesson_searches s
                   JOIN lesson_search_evidence e ON e.search_id=s.id ORDER BY s.id"""
            ).fetchall()
        expected_key = f"{lessons.BASE}/lessons/factory/stylus.md"
        assert evidence[0][0] == "hit" and evidence[1] == (
            "miss",
            lessons.catalog_digest([(expected_key, digest(method.read_bytes()))]),
        )
        assert len(evidence) == 2 and evidence[0][1] != evidence[1][1]
        with pytest.raises(Invalid, match="not current accepted evidence"):
            project.ledger.finish(
                author,
                project.report(
                    author,
                    applied_cases=[
                        {
                            "report_ref": {**ref, "sha256": "0" * 64},
                            "result": "Wrong revision",
                        }
                    ],
                ),
            )
        reuse = {"report_ref": ref, "result": "Checked spindle alignment"}
        project.ledger.finish(author, project.report(author, applied_cases=[reuse]))
        report = project.ledger.read()["nodes"][author]["report"]
        assert report is not None and report.get("applied_cases") == [reuse]

    with use_project_store(attached_a), workflow_db.database(a) as db:
        db.execute("UPDATE runs SET summary='changed' WHERE run_id=?", (run,))
    hits, stderr = search(runtime, "lapis spindle", "--include-history")
    assert hits == []
    assert f"Skipped unreadable archived evidence for {run}" in stderr


@pytest.mark.level("integration")
def test_installed_method_is_read_only_and_legacy_delete_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    checkout(root)
    installation = make_installation(tmp_path / "factory")
    locations = attach_project(installation, root)
    shutil.copytree(FACTORY_ROOT / "graphs", installation.method / "graphs")
    method = card(installation.method / "lessons", "factory", "align-common", "Use a gauge")
    legacy = card(
        root / ".factory/memory/lessons/factory", "factory", "align-common", "Use a gauge"
    )
    original = method.read_bytes()
    assert legacy.read_bytes() == original
    with use_project_store(locations):
        [entry] = lessons.lookup(root, "align-common")
        with pytest.raises(Invalid, match="read-only"):
            lessons.publish(root, entry.lesson, entry.revision, "incident", "event")
        request = teacher.TeacherJob(
            kind="user",
            delete_target=entry.lesson.id,
            incident="user",
            source="user",
            observation="remove the incorrect card",
        )
        with pytest.raises(Invalid, match="Installed method lessons are read-only"):
            teacher.enqueue(root, request)
        with pytest.raises(FileNotFoundError, match="Teacher event not found"):
            teacher.read_event(root, request.key())
        added = entry.lesson.model_copy(update={"scope": "project", "id": "align-local"})
        saved = lessons.publish(root, added, None, "incident", "event")
        assert (root / ".factory/lessons/align-local.md").is_file()
        assert digest((root / ".factory/lessons/align-local.md").read_bytes()) == saved.revision
    assert method.read_bytes() == legacy.read_bytes() == original
