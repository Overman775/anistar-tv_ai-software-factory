"""Inventory and preserve component-local files across a replacement."""

import hashlib
import os
import shutil
from pathlib import Path

from pydantic import ValidationError

from factory.integrations.contracts import Card, Installed, IntegrationError, local_directory
from factory.locations import Installation

RECEIPT = ".installation.json"


SHARED_COMPONENTS = frozenset({"acpx", "ocr", "graphify"})


def shared_component_directory(installation: Installation, name: str) -> Path:
    home = installation.home.directory
    info = home.stat()
    if home.resolve() != home or (info.st_dev, info.st_ino) != installation.home.physical_key:
        raise IntegrationError("integration_path", f"The selected installation changed at {home}.")
    if name not in SHARED_COMPONENTS:
        raise IntegrationError("integration_id", f"No shared integration named {name}.")
    return local_directory(home, "integrations", name)


def shared_component_definition(installation: Installation, name: str) -> Path:
    method = installation.method
    if not method.is_dir() or method.resolve() != method:
        raise IntegrationError("integration_path", f"Unsafe method directory at {method}.")
    if name not in SHARED_COMPONENTS:
        raise IntegrationError("integration_id", f"No shared integration named {name}.")
    return local_directory(method, "integrations", name)


def read_installation(directory: Path) -> Installed | None:
    receipt = directory / RECEIPT
    if not directory.exists():
        return None
    if (
        receipt.is_symlink()
        or receipt.is_junction()
        or (receipt.exists() and not receipt.is_file())
    ):
        raise IntegrationError("integration_path", f"Unsafe installation receipt at {receipt}.")
    try:
        return Installed.model_validate_json(receipt.read_bytes())
    except OSError, ValidationError:
        raise IntegrationError(
            "integration_receipt", f"Missing or invalid installation receipt at {receipt}."
        ) from None


def verify_installed_file(installed: Path, state: Installed, entry: Path) -> None:
    if not entry.is_relative_to(installed) or not entry.parent.resolve().is_relative_to(installed):
        raise IntegrationError(
            "integration_path", f"Installed path escapes its component: {entry}."
        )
    expected = state.files.get(entry.relative_to(installed).as_posix())
    if expected is None:
        raise IntegrationError("integration_receipt", f"No installed identity for {entry}.")
    if not entry.exists() and not entry.is_symlink():
        raise IntegrationError("integration_file_missing", f"Installed file is missing at {entry}.")
    if file_identity(entry) != expected:
        raise IntegrationError("integration_damaged", f"Installed file was changed at {entry}.")


def matches_pin(card: Card, state: Installed | None) -> bool:
    return (
        state is not None
        and state.source == card.source
        and state.skill_path == (card.skill.path if card.skill else None)
    )


def inventory(directory: Path) -> dict[str, str]:
    def require_readable(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError) or directory.exists():
            raise error

    entries: dict[str, str] = {}
    for parent, directories, files in directory.walk(on_error=require_readable):
        for name in directories[:]:
            entry = parent / name
            if entry.is_symlink() or entry.is_junction():
                directories.remove(name)
                files.append(name)
        for name in files:
            entry = parent / name
            relative = entry.relative_to(directory).as_posix()
            if relative != RECEIPT:
                entries[relative] = file_identity(entry)
    return entries


def verify_inventory(directory: Path, state: Installed) -> None:
    actual = inventory(directory)
    if actual != state.files:
        names = actual.keys() | state.files.keys()
        name = min(name for name in names if actual.get(name) != state.files.get(name))
        code = "integration_damaged" if name in state.files else "integration_unowned"
        raise IntegrationError(code, f"Shared integration file differs: {directory / name}.")


def file_identity(entry: Path) -> str:
    if entry.is_symlink() or entry.is_junction():
        return "link:" + os.readlink(entry)
    if not entry.is_file():
        raise IntegrationError("integration_path", f"Unsupported installed file at {entry}.")
    with entry.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return f"{entry.stat().st_mode & 0o777:o}:{digest}"


def adjustments(
    previous: Installed | None, local: dict[str, str], candidate: dict[str, str]
) -> tuple[list[str], list[str]]:
    owned = previous.files if previous else {}
    patched = {path for path, value in local.items() if owned.get(path) != value}
    ancestors = {parent.as_posix() for path in candidate for parent in Path(path).parents}
    preserve = []
    conflicts = []
    for path in sorted(patched):
        if candidate.get(path) == local[path]:
            continue
        if (
            path in candidate
            or path in ancestors
            or any(parent.as_posix() in candidate for parent in Path(path).parents)
        ):
            conflicts.append(path)
        else:
            preserve.append(path)
    return preserve, conflicts


def preserve_files(source: Path, destination: Path, names: list[str]) -> None:
    for name in names:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, target, follow_symlinks=False)
