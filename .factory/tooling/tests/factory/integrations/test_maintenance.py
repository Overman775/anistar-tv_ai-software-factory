"""Regressions for exact approvals, maintenance and per-component rollback."""

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from factory.database.sqlite.layout import check_layout, preflight_recovery, preflight_snapshot
from factory.database.sqlite.workflow_schema import SCHEMA
from factory.integrations.cli import available
from factory.integrations.contracts import Backend, Card, Edit, IntegrationError, load_card
from factory.integrations.service import Component, replace
from factory.integrations.sources import GIT_SKILL, target_source
from tests.factory.integrations.fixture_integrations import (
    PRERELEASE,
    REFERENCE_PATH,
    SKILL_PATH,
    USER_PATCH,
    A,
    B,
    C,
    Projects,
    Release,
    ReleaseSource,
    snapshot_files,
)


@pytest.mark.level("integration")
class MaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="factory maintenance ")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.projects = Projects.create(root)
        self.source = ReleaseSource(root / "remote source")
        self.a = self.source.publish(A)

    def component(
        self,
        root: Path,
        name: str,
        release: Release | None = None,
        backend: Backend = GIT_SKILL,
    ) -> Component:
        release = release or self.a
        component = Component(root, name, backend)
        component.directory.mkdir(parents=True, exist_ok=True)
        component.card_path.write_text(
            "# User comment\n"
            + yaml.safe_dump(
                {
                    "source": {
                        "repository": self.source.repository,
                        "version": release.version,
                        "commit": release.commit,
                    },
                    "skill": {"path": SKILL_PATH, "visible": False},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return component

    def run_operation(
        self,
        component: Component,
        operation: str,
        target: str | None = None,
        token: str | None = None,
    ) -> dict[str, object]:
        card = load_card(component.card_path)
        next_card = (
            Card(source=target_source(card.source, target), skill=card.skill) if target else card
        )
        return replace(component, card, next_card, operation, token)

    def test_exact_approval_survives_a_new_release_and_skips_uninstalled_component(self) -> None:
        self.source.publish(B)
        self.source.publish(PRERELEASE)
        component = self.component(self.projects.first, "skill")
        absent = self.component(self.projects.first, "unselected")
        failed_source = self.component(self.projects.first, "bad-source")
        failed_source.card_path.write_text(
            failed_source.card_path.read_text(encoding="utf-8").replace(
                self.source.repository, (self.projects.outside / "absent").as_uri()
            ),
            encoding="utf-8",
        )
        self.assertEqual(self.run_operation(component, "install")["status"], "installed")
        initial = snapshot_files(self.projects.first)
        offered = available(component)["target"]
        self.assertIsInstance(offered, str)
        self.assertTrue(offered.startswith(B + "@"))
        self.assertIsNone(available(absent)["installed"])
        self.assertEqual(available(failed_source)["status"], "source_unavailable")
        self.assertEqual(snapshot_files(self.projects.first), initial)
        self.source.publish(C)
        self.assertEqual(self.run_operation(absent, "update", offered)["status"], "skipped")
        self.assertEqual(self.run_operation(component, "update", offered)["status"], "installed")
        self.assertEqual(load_card(component.card_path).source.version, B)
        self.assertIn("# User comment", component.card_path.read_text(encoding="utf-8"))
        self.assertIn(B, (component.installed / REFERENCE_PATH).read_text(encoding="utf-8"))
        card = load_card(component.card_path)
        state = component.state()
        self.assertEqual(component.diagnose(card, state)["status"], "ready")
        self.assertEqual(self.run_operation(component, "update", offered)["status"], "reused")
        beta = self.source.publish("v1.4.0-rc.1")
        prerelease = self.component(self.projects.second, "preview", beta)
        next_beta = self.source.publish("v1.4.0-rc.2")
        self.assertEqual(available(prerelease)["target"], f"{next_beta.version}@{next_beta.commit}")

    def test_withdrawn_target_keeps_the_prior_installation_and_card(self) -> None:
        b = self.source.publish(B)
        component = self.component(self.projects.second, "skill")
        self.assertEqual(self.run_operation(component, "install")["status"], "installed")
        before = snapshot_files(component.directory)
        pin = available(component)["target"]
        self.source.withdraw(b)
        self.assertEqual(available(component)["status"], "up_to_date")
        result = self.run_operation(component, "update", pin)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["rollback"], {"status": "ready", "version": f"{A}@{self.a.commit}"})
        self.assertEqual(snapshot_files(component.directory), before)

    def test_update_commits_card_and_manifest_when_approved_version_is_already_installed(
        self,
    ) -> None:
        release = self.source.publish(B)
        approved = f"{B}@{release.commit}"
        manifest = self.projects.first / "release-manifest.txt"
        original_manifest = f"{A}@{self.a.commit}\n".encode()
        manifest.write_bytes(original_manifest)

        def stage(root: Path, pinned: Card, target: Card, destination: Path) -> tuple[Edit, ...]:
            GIT_SKILL.stage(root, pinned, target, destination)
            if pinned == target:
                return ()
            content = f"{target.source.target}\n".encode()
            return (Edit(manifest, content, "release", expected=manifest.read_bytes()),)

        component = self.component(
            self.projects.first, "skill", backend=Backend(stage, GIT_SKILL.check)
        )
        original_card = component.card_path.read_bytes()
        self.assertEqual(self.run_operation(component, "install")["status"], "installed")
        self.assertEqual(self.run_operation(component, "update", approved)["status"], "installed")
        component.card_path.write_bytes(original_card)
        manifest.write_bytes(original_manifest)

        before = component.diagnose(load_card(component.card_path), component.state())
        self.assertEqual(before["status"], "version_mismatch")
        self.assertEqual(before["installed"], approved)

        outcome = self.run_operation(component, "update", approved)
        card = load_card(component.card_path)
        self.assertEqual(card.source.target, approved, outcome)
        self.assertEqual(outcome["status"], "installed")
        self.assertEqual(manifest.read_bytes(), f"{approved}\n".encode())
        self.assertEqual(component.diagnose(card, component.state())["status"], "ready")

    def test_repair_preserves_outside_files_and_backs_up_confirmed_patch(self) -> None:
        component = self.component(self.projects.first, "skill")
        self.assertEqual(self.run_operation(component, "install")["status"], "installed")
        reference = component.installed / REFERENCE_PATH
        outside = component.installed / "local-notes.md"
        outside.write_bytes(USER_PATCH)
        reference.unlink()
        self.assertEqual(self.run_operation(component, "repair")["status"], "installed")
        self.assertEqual(outside.read_bytes(), USER_PATCH)
        reference.write_bytes(USER_PATCH)
        local = snapshot_files(component.directory)
        refusal = self.run_operation(component, "repair")
        self.assertEqual(refusal["status"], "confirmation_required")
        self.assertEqual(refusal["changes"], [f"installed/{REFERENCE_PATH}"])
        self.assertEqual(snapshot_files(component.directory), local)
        token = refusal["confirmation"]
        assert isinstance(token, str)
        result = self.run_operation(component, "repair", token=token)
        self.assertEqual(result["status"], "installed")
        backup = result["backup"]
        assert isinstance(backup, str)
        self.assertEqual((Path(backup) / "installed" / REFERENCE_PATH).read_bytes(), USER_PATCH)
        self.assertEqual(outside.read_bytes(), USER_PATCH)
        self.assertIn(A, reference.read_text(encoding="utf-8"))

    def test_failed_final_check_restores_actual_disk_a_and_exact_card_and_manifest_b(self) -> None:
        b = self.source.publish(B)
        c = self.source.publish(C)
        manifest = self.projects.first / "manifest.json"
        manifest.write_bytes(b"unchanged bytes for B\n")
        rejected: set[str] = {C}

        def stage(root: Path, pinned: Card, target: Card, destination: Path) -> tuple[Edit, ...]:
            GIT_SKILL.stage(root, pinned, target, destination)
            if pinned == target:
                return ()
            return (Edit(manifest, b"C\n", "release", expected=manifest.read_bytes()),)

        def check(root: Path, card: Card, installed: Path) -> dict[str, str]:
            if card.source.revision in rejected:
                raise IntegrationError("fixture_failure", f"check rejected {card.source.revision}")
            return GIT_SKILL.check(root, card, installed)

        component = self.component(self.projects.first, "skill", backend=Backend(stage, check))
        neighbor = self.component(self.projects.first, "neighbor")
        self.assertEqual(self.run_operation(component, "install")["status"], "installed")
        self.assertEqual(self.run_operation(neighbor, "install")["status"], "installed")
        self.component(self.projects.first, "skill", release=b)
        previous = snapshot_files(self.projects.first)
        for prior_status in ("ready", "diagnose_failed"):
            with self.subTest(prior_status=prior_status):
                outcome = self.run_operation(component, "update", f"{C}@{c.commit}")
                self.assertEqual(outcome["status"], "failed")
                rollback = outcome["rollback"]
                assert isinstance(rollback, dict)
                self.assertEqual(rollback["status"], prior_status)
                self.assertEqual(rollback["version"], f"{A}@{self.a.commit}")
                self.assertEqual(snapshot_files(self.projects.first), previous)
                rejected.add(A)

    def test_active_run_blocks_before_source_download(self) -> None:
        component = self.component(self.projects.first, "skill")
        initial = snapshot_files(self.projects.first)
        with patch("factory.integrations.service.current_database") as database:
            database.return_value.has_active_workflow.return_value = True
            with self.assertRaisesRegex(IntegrationError, "Stop the active"):
                self.run_operation(component, "install")
        self.assertEqual(snapshot_files(self.projects.first), initial)


@pytest.mark.level("integration")
def test_workflow_preflight_retains_the_actual_sqlite_writer_lock(tmp_path: Path) -> None:
    path = tmp_path / "workflow.sqlite3"
    competing = """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1], timeout=0.05)) as contender:
    contender.execute('BEGIN EXCLUSIVE')
"""
    with closing(sqlite3.connect(path)) as owner:
        check_layout(owner, SCHEMA, "fixture", initialize=True)
        owner.commit()
        owner.execute("BEGIN EXCLUSIVE")
        assert set(tmp_path.iterdir()) == {path}
        with pytest.raises(sqlite3.OperationalError) as locked:
            preflight_recovery(path, SCHEMA, "fixture", 0.25)
        assert locked.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        refused = subprocess.run(
            [sys.executable, "-I", "-B", "-c", competing, str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert refused.returncode != 0 and "database is locked" in refused.stderr
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            preflight_snapshot(path, lambda db: db.execute("SELECT 1 FROM runs").fetchall(), 0.5)
        owner.execute("CREATE TABLE newer_layout (id INTEGER)")
        owner.commit()
        with pytest.raises(sqlite3.DatabaseError, match="Unsupported fixture"):
            preflight_recovery(path, SCHEMA, "fixture", 1)
        owner.execute("DROP TABLE newer_layout")
        owner.commit()
    preflight_recovery(path, SCHEMA, "fixture", 1)
    assert preflight_snapshot(path, lambda db: db.execute("SELECT 1 FROM runs").fetchall(), 1) == []


@pytest.mark.level("integration")
def test_hot_rollback_preflight_reads_only_its_private_copy(tmp_path: Path) -> None:
    path = tmp_path / "workflow.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        check_layout(db, SCHEMA, "fixture", initialize=True)
        db.executemany(
            "INSERT INTO artifact_blobs(sha256,body) VALUES(?,zeroblob(65536))",
            [(str(index),) for index in range(8)],
        )
    cut = """
import os, sqlite3, sys
owner = sqlite3.connect(sys.argv[1], isolation_level=None)
owner.execute('PRAGMA cache_size=4')
owner.execute('BEGIN IMMEDIATE')
owner.execute('UPDATE artifact_blobs SET body=randomblob(65536)')
os._exit(0)
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", cut, str(path)], check=True, timeout=5)
    rollback = path.with_suffix(".sqlite3-journal")
    assert rollback.read_bytes().startswith(bytes.fromhex("d9d505f920a163d7"))
    originals = {file.name: (file.stat().st_ino, file.read_bytes()) for file in tmp_path.iterdir()}
    rows = preflight_snapshot(
        path,
        lambda db: db.execute(
            "SELECT DISTINCT body=zeroblob(65536) FROM artifact_blobs"
        ).fetchall(),
        1,
    )
    assert rows == [(1,)]
    assert {
        file.name: (file.stat().st_ino, file.read_bytes()) for file in tmp_path.iterdir()
    } == originals
