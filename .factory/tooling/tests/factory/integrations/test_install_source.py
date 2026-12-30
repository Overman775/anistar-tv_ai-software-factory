"""Exercise Local staging from working bytes and an exact Git tree."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from factory.git_environment import checkout_environment
from factory.install_source import prepare_install_source
from factory.runtime.workflow_core import Invalid

pytestmark = pytest.mark.level("integration")


def _write(root: Path, name: str, data: bytes = b"fixture\n", *, executable: bool = False) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o755 if executable else 0o644)
    return path


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        env={**checkout_environment(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _delivery(root: Path, effect: Path) -> None:
    for name in (
        "factory.example.yaml",
        "graphs/implement.yaml",
        "tooling/factory/runtime/workflow_core.py",
        "project/project.yaml",
        "tooling/bootstrap.py",
        "tooling/bin/cli.cmd",
        "tooling/factory/cli.py",
        "tooling/requirements.txt",
        "skills/factory-fixture/SKILL.md",
        "skills/factory-fixture/.owned guide.md",
        "licenses/demo/LICENSE",
        "tooling/factory/runtime/history/read.py",
    ):
        _write(root, f".factory/{name}")
    _write(
        root,
        ".factory/tooling/bin/cli",
        f"#!/bin/sh\ntouch '{effect}'\n".encode(),
        executable=True,
    )
    link = root / ".agents/skills/factory-fixture"
    link.parent.mkdir(parents=True)
    link.symlink_to("../../.factory/skills/factory-fixture", target_is_directory=True)


def test_working_and_git_sources_share_exact_inventory(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    lab = tmp_path / "source with spaces"
    lab.mkdir()
    src = lab / "factories/current/src"
    effect = tmp_path / "executed"
    _delivery(src, effect)
    lessons = src.parent / "lessons"
    _write(lessons, "chapter one.md", b"committed lesson\n")
    for name in (
        ".factory/.env",
        ".factory/factory.yaml",
        ".factory/memory/USER.md",
        ".factory/memory/lessons/factory/private.md",
        ".factory/tooling/.venv/bin/python",
        ".factory/tooling/factory/runtime/credentials.json",
        ".factory/tooling/tests/advanced.py",
        ".factory/integrations/acpx/installed/trap",
        ".factory/integrations/acpx/.backup-old/trap",
        ".factory/integrations/acpx/ca/example.crt",
        ".factory/integrations/acpx/ca/local.crt",
        ".claude/settings.local.json",
    ):
        _write(src, name, b"test-private-marker\n")
    _write(src, ".factory/integrations/acpx/integration.yaml")
    _write(src, ".factory/integrations/graphify/integration.yaml")
    _write(
        src,
        ".factory/integrations/docs-guide/integration.yaml",
        b"source:\n  repository: https://example.invalid/guide\n"
        b"  commit: 0123456789012345678901234567890123456789\n"
        b"skill:\n  path: docs/skill\n  visible: true\n",
    )
    _write(lab, ".gitattributes", b"**/requirements.txt export-ignore\n")
    _git(lab, "init", "--template=")
    _git(lab, "add", "-f", ".")
    _git(lab, "commit", "-m", "fixture")
    _write(
        lab, ".git/hooks/post-checkout", f"#!/bin/sh\ntouch '{effect}'\n".encode(), executable=True
    )
    revision = _git(lab, "rev-parse", "HEAD")
    remote = tmp_path / "bare repo.git"
    _git(tmp_path, "clone", "--bare", "--", str(lab), str(remote))
    _write(
        remote, "hooks/post-checkout", f"#!/bin/sh\ntouch '{effect}'\n".encode(), executable=True
    )

    # Generated local discovery paths and payload are absent from the pinned tree.
    for name, installed in (("graphify", "installed/skill"), ("docs-guide", "installed")):
        target = f".factory/integrations/{name}/{installed}"
        _write(src, f"{target}/SKILL.md", b"test-private-marker")
        for host in (".agents", ".claude"):
            link = src / host / f"skills/{name}"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(f"../../{target}", target_is_directory=True)

    dest = tmp_path / "install"
    with (
        prepare_install_source(
            {"kind": "local", "path": str(lab)}, destination=dest, scratch=scratch
        ) as local,
        prepare_install_source(
            {"kind": "git", "repository": str(remote), "revision": revision},
            destination=dest,
            scratch=scratch,
        ) as git,
    ):
        assert local.files == git.files
        assert local.sha256 == git.sha256
        assert git.origin.revision == revision
        paths = {entry.path: entry.mode for entry in local.files}
        assert paths[".factory/tooling/bin/cli"] == 0o100755
        launcher = local.root / ".factory/tooling/bin/cli"
        assert launcher.stat().st_mode & stat.S_IXUSR
        assert paths[".agents/skills/factory-fixture"] == 0o120000
        link_template = local.root / ".agents/skills/factory-fixture"
        assert not link_template.is_symlink()
        assert link_template.read_bytes() == b"../../.factory/skills/factory-fixture"
        assert {
            ".factory/tooling/requirements.txt",
            ".factory/skills/factory-fixture/.owned guide.md",
            ".factory/integrations/acpx/integration.yaml",
            ".factory/tooling/factory/runtime/history/read.py",
            ".factory/licenses/demo/LICENSE",
            "lessons/chapter one.md",
        } <= paths.keys()
        assert not any(b"test-private-marker" in (local.root / path).read_bytes() for path in paths)
        _write(lessons, "chapter one.md", b"modified after staging\n")
        _write(lessons, "unstaged lesson.md")
        local.verify()
        assert (local.root / "lessons/chapter one.md").read_bytes() == b"committed lesson\n"
        with prepare_install_source(
            {"kind": "local", "path": str(src)}, destination=dest, scratch=scratch
        ) as changed:
            assert changed.sha256 != git.sha256
            assert (changed.root / "lessons/unstaged lesson.md").is_file()
            assert not (git.root / "lessons/unstaged lesson.md").exists()
        launcher.write_bytes(b"changed stage")
        with pytest.raises(Invalid, match="Changed staged distribution member"):
            local.verify()
    assert list(scratch.iterdir()) == []
    assert not dest.exists()
    assert not effect.exists()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("missing", "Missing required distribution files"),
        ("missing_engine", "Missing required distribution files: .*workflow_core.py"),
        ("missing_graph", "Missing required distribution files: .*graphs/implement.yaml"),
        pytest.param(
            "disabled_launcher",
            "POSIX launcher must be executable",
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX file mode is unavailable"),
        ),
        ("discovery_escape", "Unsafe distribution link template"),
        ("discovery_missing_card", "Unsafe distribution link template"),
        ("discovery_wrong_component", "Unsafe distribution link template"),
        ("catalog", "must carry a lessons catalog"),
        ("escaping_link", "Unsafe distribution link template"),
        ("layout", "exactly one distribution layout"),
        ("foreign", "not empty or owned"),
        ("alias", "source overlaps"),
    ],
)
def test_preparation_refuses_unsafe_inputs_before_publication(
    tmp_path: Path, failure: str, message: str
) -> None:
    src = tmp_path / "source"
    dest = tmp_path / "install"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    effect = tmp_path / "executed"
    _delivery(src, effect)
    _write(src, "lessons/.gitkeep", b"")
    if failure == "missing":
        (src / ".factory/tooling/requirements.txt").unlink()
    elif failure == "missing_engine":
        (src / ".factory/tooling/factory/runtime/workflow_core.py").unlink()
    elif failure == "missing_graph":
        (src / ".factory/graphs/implement.yaml").unlink()
    elif failure == "disabled_launcher":
        (src / ".factory/tooling/bin/cli").chmod(0o644)
    elif failure == "discovery_escape":
        (src / ".agents/skills/graphify").symlink_to(
            "../../.factory/integrations/graphify/installed/../../../private-data"
        )
    elif failure in {"discovery_missing_card", "discovery_wrong_component"}:
        if failure == "discovery_wrong_component":
            _write(src, ".factory/integrations/docs-guide/integration.yaml")
            _write(src, ".factory/integrations/other-guide/integration.yaml")
        name = "docs-guide" if failure == "discovery_missing_card" else "other-guide"
        (src / ".agents/skills/docs-guide").symlink_to(
            f"../../.factory/integrations/{name}/installed"
        )
    elif failure == "catalog":
        (src / "lessons/.gitkeep").unlink()
        (src / "lessons").rmdir()
    elif failure == "escaping_link":
        external = _write(tmp_path, "private-data", b"outside distribution")
        (src / ".factory/roles").mkdir()
        (src / ".factory/roles/escape.md").symlink_to(external)
    elif failure == "layout":
        (src / "factories/current/src/.factory").mkdir(parents=True)
    elif failure == "foreign":
        _write(dest, "owner-file", b"preserve destination\n")
    else:
        dest = tmp_path / "alias"
        dest.symlink_to(src, target_is_directory=True)
        dest = dest.resolve()

    with (
        pytest.raises(Invalid, match=message),
        prepare_install_source(
            {"kind": "local", "path": str(src)}, destination=dest, scratch=scratch
        ),
    ):
        pytest.fail("Invalid distribution was exposed for publication")
    assert list(scratch.iterdir()) == []
    assert not effect.exists()
    if failure == "foreign":
        assert (dest / "owner-file").read_bytes() == b"preserve destination\n"
    elif failure != "alias":
        assert not dest.exists()
