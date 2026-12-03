"""Read upstream version inventories and stage a pinned Git skill."""

import json
import re
import shutil
import subprocess
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

import yaml
from pydantic import TypeAdapter, ValidationError

from factory.integrations.contracts import (
    Backend,
    Card,
    Edit,
    IntegrationError,
    Source,
    local_directory,
)
from factory.ocr import git_executable, isolated_environment
from factory.validation import validation_message

RELEASE = re.compile(
    r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+)|([a-zA-Z][0-9A-Za-z.-]*))?(?:\+[0-9A-Za-z.-]+)?"
)
type VersionKey = tuple[int, int, int, bool, tuple[tuple[int, str | int], ...]]


def version_key(version: str) -> VersionKey | None:
    match = RELEASE.fullmatch(version)
    if not match:
        return None
    major, minor, patch, semver, suffix = match.groups()
    prerelease = semver or suffix
    segments = semver.split(".") if semver else re.findall(r"[A-Za-z]+|[0-9]+", suffix or "")
    identifiers = tuple(
        (0, int(segment)) if segment.isdecimal() else (1, segment.lower()) for segment in segments
    )
    return int(major), int(minor), int(patch), prerelease is None, identifiers


def latest(source: Source, options: dict[str, str | None]) -> Source | None:
    current = version_key(source.version or "")
    allowed = []
    for version, commit in options.items():
        key = version_key(version)
        if key and (not current or (key > current and (not current[3] or key[3]))):
            allowed.append((key, version, commit))
    if not allowed:
        return None
    _, version, commit = max(allowed, key=lambda option: option[0])
    return Source.model_validate({**source.model_dump(), "version": version, "commit": commit})


def fetch(url: str) -> bytes:
    try:
        with urlopen(url, timeout=25) as stream:
            return bytes(stream.read())
    except OSError, HTTPException:
        raise IntegrationError(
            "integration_source", "The upstream release inventory or asset is unavailable."
        ) from None


def git(home: Path, root: Path, *args: str) -> str:
    environment = isolated_environment(home)
    executable = git_executable(environment["PATH"])
    arguments = [
        executable,
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.https.allow=always",
        "-c",
        "protocol.file.allow=always",
        *args,
    ]
    try:
        return subprocess.run(
            arguments,
            cwd=root,
            env=environment,
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        ).stdout
    except OSError, subprocess.SubprocessError:
        raise IntegrationError(
            "integration_source", f"Git {args[0]} failed for the pinned source."
        ) from None


def tags(repository: str) -> dict[str, str | None]:
    with TemporaryDirectory(prefix="factory-integration-git-") as directory:
        home = Path(directory)
        output = git(home, home, "ls-remote", "--tags", "--", repository)
    revisions: dict[str, str | None] = {}
    for line in output.splitlines():
        commit, tag = line.split("\t", 1)
        name = tag.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            revisions[name[:-3]] = commit
        else:
            revisions.setdefault(name, commit)
    return revisions


def git_available(source: Source) -> Source | None:
    assert source.repository
    return latest(source, tags(source.repository))


def target_source(source: Source, target: str) -> Source:
    version, separator, commit = target.partition("@")
    if source.repository:
        fields = (
            {"version": version, "commit": commit}
            if separator
            else {"version": None, "commit": version}
        )
    else:
        if separator:
            raise IntegrationError(
                "integration_target", "A package target requires only its version."
            )
        fields = {"version": version}
    try:
        selected = Source.model_validate({**source.model_dump(), **fields})
    except ValidationError as exc:
        raise IntegrationError(
            "integration_target", validation_message("Update target", exc, TypeAdapter(Source))
        ) from None
    previous = version_key(source.version or "")
    selected_key = version_key(selected.version or "")
    if (
        selected != source
        and previous
        and (
            selected_key is None
            or selected_key <= previous
            or (previous[3] and not selected_key[3])
        )
    ):
        raise IntegrationError(
            "integration_target", "Select a newer release in the card's update channel."
        )
    return selected


def card_update(path: Path, source: Source) -> Edit:
    """Change source pins while preserving unrelated YAML and comments."""
    original = path.read_bytes()
    document = original.decode("utf-8")
    root = yaml.compose(document)
    assert isinstance(root, yaml.MappingNode)
    source_node = field_node(root, "source")
    assert isinstance(source_node, yaml.MappingNode)
    changes: list[tuple[int, int, str]] = []
    for key, value in (("version", source.version), ("commit", source.commit)):
        if value is None:
            continue
        old = field_node(source_node, key)
        if old:
            changes.append((old.start_mark.index, old.end_mark.index, json.dumps(value)))
        elif source_node.flow_style:
            offset = source_node.end_mark.index - 1
            changes.append((offset, offset, f", {key}: {json.dumps(value)}"))
        else:
            offset = source_node.start_mark.index
            ending = "\r\n" if "\r\n" in document else "\n"
            padding = " " * source_node.start_mark.column
            changes.append((offset, offset, f"{key}: {json.dumps(value)}{ending}{padding}"))
    for start, end, text in sorted(changes, reverse=True):
        document = document[:start] + text + document[end:]
    return Edit(path, document.encode("utf-8"), "source.version / source.commit", expected=original)


def field_node(mapping: yaml.MappingNode, name: str) -> yaml.Node | None:
    return next(
        (
            value
            for key, value in mapping.value
            if isinstance(key, yaml.ScalarNode) and key.value == name
        ),
        None,
    )


def git_stage(_root: Path, _pinned: Card, card: Card, destination: Path) -> tuple[Edit, ...]:
    if not (card.skill and card.source.repository and card.source.commit) or card.source.package:
        raise IntegrationError(
            "integration_card",
            "An external skill requires source.repository, source.commit and skill.path.",
        )
    with TemporaryDirectory(prefix="factory-integration-source-") as directory:
        home = Path(directory)
        repository = home / "source"
        repository.mkdir()
        git(home, repository, "init", "--quiet", "--template=")
        git(
            home,
            repository,
            "fetch",
            "--quiet",
            "--depth=1",
            "--",
            card.source.repository,
            card.source.commit,
        )
        git(home, repository, "checkout", "--quiet", "--detach", card.source.commit)
        folder = local_directory(repository, *Path(card.skill.path).parts)
        if not (folder / "SKILL.md").is_file() or (folder / "SKILL.md").is_symlink():
            raise IntegrationError(
                "integration_skill",
                f"The pinned source has no regular SKILL.md at {card.skill.path}.",
            )
        shutil.copytree(
            folder,
            destination,
            symlinks=True,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git"),
        )
    for link in destination.rglob("*"):
        if link.is_symlink() and not link.resolve().is_relative_to(destination):
            raise IntegrationError(
                "integration_skill",
                f"The skill link escapes its installed directory: {link.relative_to(destination)}.",
            )
    return ()


def git_check(_root: Path, card: Card, installed: Path) -> dict[str, str]:
    path = installed / "SKILL.md"
    if not path.is_file() or path.is_symlink():
        raise IntegrationError(
            "integration_skill", f"External skill has no regular SKILL.md at {path}."
        )
    return {"path": str(path), "revision": card.source.revision}


GIT_SKILL = Backend(
    git_stage, git_check, available=git_available, skill_directory=lambda path: path
)
