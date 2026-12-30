"""Exercise distribution of a retained Teacher proposal through Git and installation."""

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from factory.locations import Installation, attach_project, resolve_project
from factory.runtime import teacher
from tests.factory.integrations.test_install_home import download as download
from tests.factory.integrations.test_install_home import execute
from tests.factory.integrations.test_install_home import offline as offline
from tests.factory.integrations.test_install_update import _copy_source, _execute, _project
from tests.factory.runtime.knowledge.test_teacher_project import exercise_owned_proposal
from tests.factory.test_locations import git


@pytest.mark.level("integration")
def test_reviewed_lesson_distribution(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    offline: tuple[Path, Path, dict[str, str], Path],
) -> None:
    _, home, env, asset = offline
    source = _copy_source(home.parent)
    git(source, "init", "-q", "-b", "main")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "Factory baseline")
    launcher = source / ".factory/tooling/bin/cli"
    _execute(launcher, env, "install", "--ocr-asset", str(asset))
    factory = home / ".factory/bin/factory"
    installation = Installation.installed(
        home / ".factory", cli_file=home / ".factory/engine/factory/cli.py"
    )

    def update_after_closed(
        root: Path,
        installed: Installation,
        cli: Any,
        public: Any,
        event: str,
        document: str,
        incident: str,
    ) -> None:
        old_handlers = teacher.handler_hashes()
        handler = source / ".factory/tooling/factory/runtime/teacher.py"
        handler.write_bytes(handler.read_bytes() + b"\n# Updated fixture loader\n")
        assert _execute(factory, env, "update")["status"] == "updated"
        monkeypatch.setattr(teacher, "PACKAGE", installed.engine / "factory")
        assert any(p["document"] == document for p in public(root, "route", event)["proposals"])
        # I6 forbids updating with an unsettled job. Simulate a restored old
        # pending record only after the guarded update, to test drift refusal.
        with monkeypatch.context() as old:
            old.setattr(teacher, "handler_hashes", lambda: old_handlers)
            stale = cli(root, "user", incident, "fixture", "unrelated open job", "--capture")
        public(root, "teacher-launch", stale, error="Restore the registered Teacher handlers")
        with monkeypatch.context() as restored:
            restored.setattr(teacher, "handler_hashes", lambda: old_handlers)
            dispatch = cli(root, "teacher-launch", stale)["dispatch_id"]
            cli(root, "teacher-launch", stale, "--bind", dispatch, "fixture-old-handler")
            cli(root, "complete", stale, "--dispatch", dispatch, "--reason", "No lesson")

    def distribute(
        root: Path,
        other: Path,
        path: Path,
        installation: Any,
        cli: Any,
        public: Any,
        event: str,
        document: str,
        incident: str,
    ) -> None:
        relative = path.relative_to(root)
        binding = resolve_project(installation, root)
        assert binding is not None
        private_markers = (
            str(root),
            binding.project.local_id,
            incident,
            event,
            document,
            "A private project preference",
        )
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", "-q", str(root), str(clone)], check=True)
        reader_home = tmp_path / "reader-home"
        reader_home.mkdir()
        reader_env = {**env, "HOME": str(reader_home)}
        _execute(launcher, reader_env, "install", "--ocr-asset", str(asset))
        reader_install = Installation.installed(
            reader_home / ".factory", cli_file=reader_home / ".factory/engine/factory/cli.py"
        )
        attach_project(reader_install, clone)
        reader_factory = reader_home / ".factory/bin/factory"
        reader_result, _ = execute(
            reader_factory, reader_env, "lessons", "--workspace", str(clone), "search", "cobalt"
        )
        assert cast(Any, reader_result)[0]["id"] == "cobalt-lesson"
        assert not (clone / ".factory/memory/workflow.sqlite3").exists()
        # The tracked policy names a private local file. The second user supplies
        # their own file after the clone/search proof; it never enters Git.
        (clone / ".git/info/exclude").write_text(".factory/local-owner.md\n")
        (clone / ".factory/local-owner.md").write_text("Second user preference")
        git(clone, "check-ignore", ".factory/local-owner.md")
        tracked = subprocess.check_output(["git", "ls-files"], cwd=clone, text=True)
        assert str(relative) in tracked
        assert "workflow.sqlite3" not in tracked and "cache/" not in tracked
        blob = subprocess.check_output(["git", "show", f"HEAD:{relative}"], cwd=clone, text=True)
        for private in private_markers:
            assert private not in blob

        # B explicitly fetched the selected card in the M3 scenario. Transfer
        # an approved amendment through ordinary Git, preserving old metadata.
        bcard = other / relative
        text = bcard.read_text().replace("---\n", "---\nlegacy_note: approved-source\n", 1)
        bcard.write_text(
            text.replace("Read the cobalt indicator", "Read the cobalt indicator carefully")
        )
        git(other, "add", str(relative))
        git(other, "commit", "-qm", "Review project amendment")
        git(root, "fetch", str(other), "HEAD")
        git(root, "restore", "--source", "FETCH_HEAD", str(relative))
        git(root, "add", str(relative))
        git(root, "commit", "-qm", "Accept amendment")
        assert "legacy_note: approved-source" in path.read_text(encoding="utf-8")
        assert cli(root, "search", "cobalt")[0]["id"] == "cobalt-lesson"
        bcard.unlink()
        assert public(other, "search", "cobalt") == []
        git(other, "restore", str(relative))
        assert public(other, "search", "cobalt")[0]["id"] == "cobalt-lesson"
        original = bcard.read_text()
        successor = bcard.with_name("cobalt-successor.md")
        successor.write_text(original.replace("id: cobalt-lesson", "id: cobalt-successor"))
        bcard.write_text(
            original.replace(
                "id: cobalt-lesson", "id: cobalt-lesson\nreplaced_by: cobalt-successor"
            )
        )
        assert public(other, "search", "cobalt")[0]["id"] == "cobalt-successor"
        successor.unlink()
        bcard.write_text(original)

        third = _project(home.parent / "Gamma", factory, env)
        alpha = _project(home.parent / "Alpha", factory, env)
        result, _ = execute(factory, env, "lessons", "--workspace", str(third), "search", "cobalt")
        assert cast(Any, result) == []

        # Promotion is a reviewed, sanitized factory-source change, not an
        # installed-file mutation or a replay of project-private provenance.
        header, action = path.read_text(encoding="utf-8").removeprefix("---\n").split("---\n", 1)
        metadata = yaml.safe_load(header)
        approved_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()
        approved_link = f"git:{approved_commit}:{relative}"
        assert subprocess.check_output(
            ["git", "show", f"{approved_commit}:{relative}"], cwd=root, text=True
        ) == path.read_text(encoding="utf-8")
        metadata.update(id="common-cobalt", scope="factory", sources={"approved": [approved_link]})
        common = source / "lessons/common-cobalt.md"
        marker = home / "should-not-execute"
        common.write_text(
            "---\n"
            + yaml.safe_dump(metadata, sort_keys=False)
            + "---\n"
            + action
            + "\n`$(touch should-not-execute)`\n"
        )
        git(source, "add", "lessons/common-cobalt.md")
        git(source, "commit", "-qm", "Review portable lesson")
        installed = home / ".factory/factories/current/lessons/common-cobalt.md"
        assert _execute(factory, env, "update")["status"] == "updated"
        assert installed.read_bytes() == common.read_bytes()
        assert approved_link in installed.read_text()
        found, _ = execute(factory, env, "lessons", "--workspace", str(third), "search", "cobalt")
        assert cast(Any, found)[0]["id"] == "common-cobalt"
        assert not marker.exists()
        alpha_found, _ = execute(
            factory, env, "lessons", "--workspace", str(alpha), "search", "cobalt"
        )
        assert cast(Any, alpha_found)[0]["id"] == "common-cobalt"
        # A permitted amendment from B goes to the source and through update.
        proposal = other / "common-amendment.md"
        proposal.write_text(common.read_text().replace("carefully", "after stabilization"))
        common.write_bytes(proposal.read_bytes())
        git(source, "add", "lessons/common-cobalt.md")
        git(source, "commit", "-qm", "Review B amendment")
        assert _execute(factory, env, "update")["status"] == "updated"
        assert installed.read_bytes() == common.read_bytes()
        updated, _ = execute(factory, env, "lessons", "--workspace", str(alpha), "search", "cobalt")
        assert "after stabilization" in cast(Any, updated)[0]["action"]
        author_results, _ = execute(
            factory, env, "lessons", "--workspace", str(root), "search", "cobalt"
        )
        common_result = next(
            item for item in cast(Any, author_results) if item["id"] == "common-cobalt"
        )
        assert "after stabilization" in common_result["action"]
        assert "legacy_note: approved-source" in installed.read_text()
        before = installed.read_bytes()
        edited = before + b"\nlocal edit\n"
        installed.write_bytes(edited)
        error = _execute(factory, env, "update", passes=False)
        assert "differs from the installation receipt" in error["message"]
        assert installed.read_bytes() == edited
        assert common.read_bytes() == before
        assert "legacy_note: approved-source" in installed.read_text()
        for private in private_markers:
            assert private not in subprocess.check_output(
                ["git", "show", "HEAD:lessons/common-cobalt.md"], cwd=source, text=True
            )
        receipt = json.loads((home / ".factory/installation.json").read_text())
        record = receipt["files"]["factories/current/lessons/common-cobalt.md"]
        assert record["sha256"] == hashlib.sha256(before).hexdigest()

    exercise_owned_proposal(
        tmp_path, request, monkeypatch, distribute, installation, update_after_closed
    )
