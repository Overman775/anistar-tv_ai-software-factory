"""Find the accepted Review policy and its project-relative inputs."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath

from factory.git_environment import checkout_environment
from factory.isolated_runs.binding import (
    control_directory,
    overlay_path,
    read_binding,
    uses_factory_overlay,
)
from factory.project.profile_io import parse_yaml
from factory.project.profile_rules import relative
from factory.review.path_policy import RULES_DIRECTORY, Reader, disk_reader
from factory.runtime.workflow_core import require

RULE_FILE = "review-rules.yaml"


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", *args],
        cwd=root,
        env=checkout_environment(),
        capture_output=True,
        check=True,
    ).stdout


def git_reader(root: Path, revision: str) -> Reader:
    def read(path: str) -> bytes | None:
        relative(path)
        prefix: list[str] = []
        for part in PurePosixPath(path).parts:
            prefix.append(part)
            entry = git(root, "ls-tree", "-z", revision, "--", "/".join(prefix))
            if not entry:
                return None
            mode = entry.split(b" ", 1)[0]
            expected = (
                {b"040000"}
                if len(prefix) < len(PurePosixPath(path).parts)
                else {b"100644", b"100755"}
            )
            if mode not in expected:
                raise ValueError(f"Invalid accepted path: {'/'.join(prefix)}")
        return git(root, "show", f"{revision}:./{path}")

    return read


def factory_reader(root: Path, factory_root: Path, revision: str) -> Reader:
    factory_root = factory_root.resolve()
    if uses_factory_overlay(root):
        verify_overlay(root)
        return disk_reader(factory_root)
    if not factory_root.is_relative_to(root.resolve()):
        return disk_reader(factory_root)
    prefix = factory_root.relative_to(root.resolve())
    read_tree = git_reader(root, revision)
    return lambda path: read_tree((prefix / path).as_posix())


def project_reader(root: Path, revision: str) -> Reader:
    tracked = git_reader(root, revision)
    if not uses_factory_overlay(root):
        return tracked
    verify_overlay(root)
    installed = disk_reader(root)
    return lambda path: installed(path) if overlay_path(path) else tracked(path)


def verify_overlay(root: Path) -> None:
    from factory.isolated_runs.project import overlay_digest
    from factory.runtime.workflow_config import load_config

    directory = control_directory()
    assert directory is not None
    binding = read_binding(directory)
    config = load_config(root / binding.config_path)
    require(
        overlay_digest(root, config) == binding.overlay_sha256,
        "The factory installation changed after isolated run submission",
    )


def configured_project(read_factory: Reader, factory_prefix: str = ".factory") -> str:
    content = read_factory("factory.yaml")
    settings = parse_yaml(content) if content else None
    if not isinstance(settings, dict):
        raise ValueError("Missing accepted factory configuration")
    return (PurePosixPath(factory_prefix) / relative(settings.get("project"))).as_posix()


def map_locations(profile: str) -> tuple[str, str]:
    return f"{RULES_DIRECTORY}/{RULE_FILE}", str(PurePosixPath(profile).with_name(RULE_FILE))
