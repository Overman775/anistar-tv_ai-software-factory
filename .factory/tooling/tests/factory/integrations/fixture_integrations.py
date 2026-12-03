"""Disposable projects and release data for local integration acceptance tests."""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

A = "v1.0.0"
B = "v1.1.0"
C = "v1.2.0"
PRERELEASE = "v1.3.0-rc.1"
SKILL_PATH = "skills/fixture-guide"
REFERENCE_PATH = "references/version.md"
PROBE_PATH = "scripts/fixture-probe"
CORRUPT_FILE = b"corrupt integration contents\n"
USER_PATCH = b"User-maintained integration guidance.\n"


def git(root: Path, *args: str) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2000-01-01T00:00:00Z",
    )
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Integration Fixture",
            "-c",
            "user.email=integration@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=.git/disabled-hooks",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        env=environment,
        encoding="utf-8",
    ).strip()


def _init_repo(root: Path) -> None:
    root.mkdir()
    git(root, "init", "--quiet", "--initial-branch=main", "--object-format=sha1", "--template=")


def write_probe(path: Path, output: str, *, check_ok: bool = True) -> None:
    """Provide distinguishable working output and an optional failed version check."""
    path.parent.mkdir(parents=True, exist_ok=True)
    check = (
        ""
        if check_ok
        else (
            'if [ "${1-}" = "--version" ]; then\n'
            "    printf '%s\\n' 'fixture version check failed' >&2\n"
            "    exit 23\n"
            "fi\n"
        )
    )
    path.write_text(
        f"#!/bin/sh\n{check}printf '%s\\n' {shlex.quote(output)}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


@dataclass(frozen=True)
class Projects:
    first: Path
    second: Path
    outside: Path

    @classmethod
    def create(cls, root: Path) -> Projects:
        root = root.resolve()
        first = root / "project-one"
        second = root / "project two"
        outside = root / "outside"
        for project in (first, second):
            _init_repo(project)
            factory_project = project / ".factory/project"
            factory_project.mkdir(parents=True)
            (factory_project / "project.yaml").write_text(
                f"id: {project.name.replace(' ', '-')}\n", encoding="utf-8"
            )
            git(project, "add", "--", ".factory/project/project.yaml")
            git(project, "commit", "--quiet", "-m", "Project baseline")
        outside.mkdir()
        return cls(first, second, outside)


@dataclass(frozen=True)
class Release:
    version: str
    commit: str


class ReleaseSource:
    """A local Git source with explicit release publication and withdrawal."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        _init_repo(self.root)
        (self.root / "README.md").write_text("Integration fixture source.\n", encoding="utf-8")
        git(self.root, "add", "--", "README.md")
        git(self.root, "commit", "--quiet", "-m", "Source baseline")

    @property
    def repository(self) -> str:
        return self.root.as_uri()

    def publish(self, version: str, *, stage_ok: bool = True, check_ok: bool = True) -> Release:
        git(self.root, "switch", "--quiet", "--detach", "main")
        skill = self.root / SKILL_PATH
        if stage_ok:
            reference = skill / REFERENCE_PATH
            reference.parent.mkdir(parents=True, exist_ok=True)
            reference.write_text(f"Fixture guidance for {version}.\n", encoding="utf-8")
            (skill / "SKILL.md").write_text(
                "---\nname: fixture-guide\ndescription: Read fixture guidance.\n---\n\n"
                f"Read [the fixture reference]({REFERENCE_PATH}) for {version}.\n",
                encoding="utf-8",
            )
            write_probe(skill / PROBE_PATH, version, check_ok=check_ok)
        (self.root / "release.txt").write_text(f"{version}\n", encoding="utf-8")
        git(self.root, "add", "--all")
        git(self.root, "commit", "--quiet", "-m", f"Fixture release {version}")
        git(self.root, "tag", "--no-sign", version)
        commit = git(self.root, "rev-parse", "HEAD")
        git(self.root, "switch", "--quiet", "main")
        return Release(version, commit)

    def withdraw(self, release: Release) -> None:
        """Make the release unavailable even when requested by its pinned commit."""
        git(self.root, "tag", "--delete", release.version)
        git(self.root, "reflog", "expire", "--expire=now", "--all")
        git(self.root, "prune", "--expire=now")


@dataclass(frozen=True)
class FileState:
    mode: int
    modified_ns: int
    content: bytes | str


def snapshot_files(root: Path) -> dict[Path, FileState]:
    """Capture contents, modes, modification times and literal symlink targets."""
    snapshot: dict[Path, FileState] = {}
    for directory, subdirs, files in root.walk():
        if directory == root and ".git" in subdirs:
            subdirs.remove(".git")
        for name in files:
            path = directory / name
            stat = path.lstat()
            content = os.readlink(path) if path.is_symlink() else path.read_bytes()
            snapshot[path.relative_to(root)] = FileState(stat.st_mode, stat.st_mtime_ns, content)
    return snapshot
