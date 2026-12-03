"""Inventory and preserve component-local files across a replacement."""

import hashlib
import os
import shutil
from pathlib import Path

from factory.integrations.contracts import Installed, IntegrationError

RECEIPT = ".installation.json"


def inventory(directory: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for parent, directories, files in directory.walk():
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
