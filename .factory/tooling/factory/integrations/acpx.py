"""Install and check the npm ACPX client without opening agent sessions."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from factory.integrations.contracts import Backend, Card, Edit, IntegrationError, Source
from factory.integrations.sources import fetch, field_node, latest
from factory.ocr import isolated_environment
from factory.project.profile_io import parse_yaml

CLIENT_DIRECTORY = Path("integrations/acpx/installed")
CLIENT_BIN = Path("node_modules/.bin/acpx")
CLIENT_COMMAND = (CLIENT_DIRECTORY / CLIENT_BIN).as_posix()
LEGACY_COMMAND = ".acpx/node_modules/.bin/acpx"
REGISTRY = "https://registry.npmjs.org"


def client_path(installed: Path) -> Path:
    path = installed / CLIENT_BIN
    return path.with_suffix(".cmd") if os.name == "nt" else path


def client_executable(installed: Path) -> Path:
    path = client_path(installed)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise IntegrationError(
            "integration_missing",
            f"ACPX is not installed on this machine at {path}. Run integrations install acpx.",
        )
    if installed.resolve() != installed or not path.resolve().is_relative_to(installed):
        raise IntegrationError(
            "integration_path", f"ACPX executable escapes its installation: {path}."
        )
    return path


def validate(card: Card) -> str:
    source = card.source
    if source.package != "acpx" or not source.version or source.repository or card.skill:
        raise IntegrationError(
            "integration_card", "ACPX requires source.package acpx and a pinned version."
        )
    return source.version


def run_client(
    arguments: list[str], directory: Path, environment: dict[str, str], operation: str
) -> str:
    try:
        result = subprocess.run(
            arguments,
            cwd=directory,
            env=environment,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError("acpx_command", f"ACPX {operation} failed: {exc}.") from None
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        detail = lines[0] if lines else f"exit code {result.returncode}"
        raise IntegrationError("acpx_command", f"ACPX {operation} failed: {detail}.")
    return result.stdout.strip()


def stage(_root: Path, _pinned: Card, card: Card, destination: Path) -> tuple[Edit, ...]:
    version = validate(card)
    with TemporaryDirectory(prefix="factory-acpx-") as directory:
        environment = isolated_environment(Path(directory))
        npm = shutil.which("npm", path=environment["PATH"])
        node = shutil.which("node", path=environment["PATH"])
        if not (npm and node):
            raise IntegrationError("acpx_prerequisite", "ACPX requires Node.js and npm on PATH.")
        run_client(
            [
                npm,
                "install",
                "--prefix",
                str(destination),
                "--registry",
                REGISTRY,
                "--save-exact",
                "--engine-strict",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--no-update-notifier",
                f"acpx@{version}",
            ],
            Path(directory),
            environment,
            "installation",
        )
    return ()


def check(_root: Path, card: Card, installed: Path) -> dict[str, str]:
    expected = validate(card)
    path = client_executable(installed)
    with TemporaryDirectory(prefix="factory-acpx-check-") as directory:
        home = Path(directory)
        actual = run_client([str(path), "--version"], home, isolated_environment(home), "--version")
    if actual != expected:
        raise IntegrationError(
            "acpx_version", f"ACPX at {path} returned {actual!r}; expected {expected}."
        )
    return {"path": str(path), "version": actual}


def available(source: Source) -> Source | None:
    try:
        versions = json.loads(fetch(f"{REGISTRY}/acpx"))["versions"]
        if not isinstance(versions, dict):
            raise ValueError("versions")
        return latest(source, dict.fromkeys(versions))
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, IntegrationError):
            raise
        raise IntegrationError(
            "integration_source", "Cannot read ACPX releases from npm."
        ) from None


def migrate(root: Path) -> tuple[Edit, ...]:
    path = root / ".factory" / "factory.yaml"
    if path.is_symlink() or path.is_junction():
        raise IntegrationError(
            "integration_path", f"Expected project-local ACPX settings at {path}."
        )
    if not path.exists():
        return ()
    raw = path.read_bytes()
    try:
        document = raw.decode("utf-8")
        parsed = parse_yaml(document)
        settings = parsed.get("acpx") if isinstance(parsed, dict) else None
        if settings is None:
            return ()
        return client_edit(path, document, raw, parsed)
    except ValueError, yaml.YAMLError:
        raise IntegrationError(
            "acpx_migration",
            f"Cannot safely edit acpx.command in {path}.",
        ) from None


def client_edit(
    path: Path, document: str, raw: bytes, parsed: dict[str, object]
) -> tuple[Edit, ...]:
    settings = parsed["acpx"]
    if not isinstance(settings, dict) or not isinstance(command := settings.get("command"), str):
        raise ValueError("acpx.command")
    if command == CLIENT_COMMAND:
        return ()
    root = yaml.compose(document, Loader=yaml.SafeLoader)
    assert isinstance(root, yaml.MappingNode)
    section = field_node(root, "acpx")
    if not isinstance(section, yaml.MappingNode):
        raise ValueError("acpx")
    value = field_node(section, "command")
    if not isinstance(value, yaml.ScalarNode) or value.start_mark.index < section.start_mark.index:
        raise ValueError("acpx.command")
    start, end = value.start_mark.index, value.end_mark.index
    suffix = (
        "\r\n"
        if document[start:end].endswith("\r\n")
        else "\n"
        if document[start:end].endswith("\n")
        else ""
    )
    updated = document[:start] + json.dumps(CLIENT_COMMAND) + suffix + document[end:]
    settings["command"] = CLIENT_COMMAND
    if parse_yaml(updated) != parsed:
        raise ValueError("acpx.command")
    is_legacy = command.replace("\\", "/") in {LEGACY_COMMAND, LEGACY_COMMAND + ".cmd"}
    return (Edit(path, updated.encode(), "acpx.command", conflict=not is_legacy, expected=raw),)


ACPX = Backend(stage, check, migrate=migrate, available=available)
