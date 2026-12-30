"""Find the accepted Review policy and its project-relative inputs."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import Protocol

from factory.git_environment import checkout_environment
from factory.isolated_runs.binding import (
    control_directory,
    overlay_path,
    read_binding,
)
from factory.project.profile_io import (
    bound_project_locations,
    parse_yaml,
    safe_path,
    selected_config_project,
)
from factory.project.profile_rules import relative
from factory.review.path_policy import RULES_DIRECTORY, Reader, disk_reader
from factory.runtime.workflow_core import graph_identity, require
from factory.source_digest import source_digest

RULE_FILE = "review-rules.yaml"
INSTALLED_PROFILE = ".factory/project.yaml"


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs", *args],
        cwd=root,
        env=checkout_environment(),
        capture_output=True,
        check=True,
    ).stdout


class _GitRunner(Protocol):
    def __call__(self, root: Path, *args: str) -> bytes: ...


def git_reader(root: Path, revision: str, *, run: _GitRunner | None = None) -> Reader:
    execute = git if run is None else run

    def read(path: str) -> bytes | None:
        relative(path)
        prefix: list[str] = []
        for part in PurePosixPath(path).parts:
            prefix.append(part)
            entry = execute(root, "ls-tree", "-z", revision, "--", "/".join(prefix))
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
        return execute(root, "show", f"{revision}:./{path}")

    return read


def method_root(root: Path, source_root: Path) -> Path:
    selected = selected_config_project(root)
    if selected is None:
        return source_root
    installation, _ = selected
    method, engine = installation.method, installation.engine
    checkout = root.resolve()
    require(
        all(
            path.is_dir()
            and path.resolve() == path
            and not path.is_relative_to(checkout)
            and not checkout.is_relative_to(path)
            for path in (method, engine)
        ),
        "Review requires the bound method and engine outside the candidate checkout",
    )
    return method


def method_pin(root: Path, factory_root: Path) -> dict[str, str] | None:
    from factory.runtime.workflow_config import installed_review_settings

    if bound_project_locations(root) is None:
        return None
    method = method_root(root, factory_root)
    settings, _ = installed_review_settings(safe_path(method, "factory.yaml"))
    files = source_digest(method, exclude_root=frozenset({"factory.yaml"}))
    return {"root": str(method), "sha256": graph_identity([files, settings])}


def factory_reader(root: Path, factory_root: Path, revision: str | None) -> Reader:
    factory_root = method_root(root, factory_root)
    factory_root = factory_root.resolve()
    if verified_overlay(root):
        return disk_reader(factory_root)
    if revision is None or not factory_root.is_relative_to(root.resolve()):
        return disk_reader(factory_root)
    prefix = factory_root.relative_to(root.resolve())
    read_tree = git_reader(root, revision)
    return lambda path: read_tree((prefix / path).as_posix())


def project_reader(root: Path, revision: str | None) -> Reader:
    selected = selected_config_project(root)
    require(
        revision is not None or selected is None, "Installed Review requires an accepted Git base"
    )
    overlay = verified_overlay(root)
    if revision is None:
        return disk_reader(root)
    tracked = git_reader(root, revision)
    if not overlay or selected is not None:
        return tracked
    installed = disk_reader(root)
    return lambda path: installed(path) if overlay_path(path) else tracked(path)


def installed_profile(root: Path, supplied: str | None) -> str | None:
    if selected_config_project(root) is None:
        return supplied
    require(supplied in (None, INSTALLED_PROFILE), "Review profile differs from the bound project")
    return INSTALLED_PROFILE


def verified_overlay(root: Path) -> bool:
    from factory.isolated_runs.project import overlay_digest
    from factory.runtime.workflow_config import load_config

    directory = control_directory()
    if directory is None:
        return False
    binding = read_binding(directory)
    require(
        Path(binding.workspace) == root.resolve(),
        "Review workspace differs from the isolated run binding",
    )
    if binding.overlay_sha256 is None:
        return False
    config = load_config(root / binding.config_path)
    require(
        overlay_digest(root, config) == binding.overlay_sha256,
        "The factory installation changed after isolated run submission",
    )
    return True


def configured_project(read_factory: Reader, factory_prefix: str = ".factory") -> str:
    content = read_factory("factory.yaml")
    settings = parse_yaml(content) if content else None
    if not isinstance(settings, dict):
        raise ValueError("Missing accepted factory configuration")
    return (PurePosixPath(factory_prefix) / relative(settings.get("project"))).as_posix()


def map_locations(profile: str) -> tuple[str, str]:
    return f"{RULES_DIRECTORY}/{RULE_FILE}", str(PurePosixPath(profile).with_name(RULE_FILE))
