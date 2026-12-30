"""Read and write the ownership receipt without composing the installed CLI."""

import json
import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from factory.install_source import OwnedFile
from factory.runtime.workflow_core import atomic_json, require

RECEIPT = "installation.json"


class InstallRecord(TypedDict):
    version: Literal[1]
    origin: dict[str, str | None]
    source_sha256: str
    home: str
    directory: tuple[int, int]
    ready: bool
    files: dict[str, OwnedFile]
    environment: NotRequired[tuple[int, int]]
    repairing: NotRequired[bool]


def _key(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _canonical_directory(path: Path) -> None:
    require(path.is_absolute() and path.resolve() == path, f"Use a canonical absolute path: {path}")
    if path.exists():
        mode = path.stat().st_mode
        require(
            path.is_dir() and not mode & 0o022 and path.stat().st_uid == os.geteuid(),
            f"Unsafe Factory directory: {path}",
        )


def _regular(path: Path) -> bool:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unsafe Factory path: {path}")
    if not path.exists():
        return False
    info = path.stat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022,
        f"Unsafe Factory file: {path}",
    )
    return True


def read_receipt(home: Path) -> InstallRecord:
    _canonical_directory(home)
    path = home / RECEIPT
    require(_regular(path), f"Missing installation receipt at {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    require(
        isinstance(data, dict)
        and data.get("version") == 1
        and data.get("home") == str(home)
        and data.get("directory") == list(_key(home))
        and type(data.get("ready")) is bool
        and isinstance(data.get("files"), dict)
        and isinstance(data.get("origin"), dict),
        f"Factory receipt does not belong to {home}",
    )
    record = InstallRecord(
        version=1,
        origin=data["origin"],
        source_sha256=data["source_sha256"],
        home=str(home),
        directory=_key(home),
        ready=data["ready"],
        files={name: OwnedFile(**entry) for name, entry in data["files"].items()},
    )
    if "environment" in data:
        device, inode = data["environment"]
        require(type(device) is int and type(inode) is int, "Malformed environment witness")
        record["environment"] = (device, inode)
    if "repairing" in data:
        require(data["repairing"] is True, "Malformed repair status")
        record["repairing"] = True
    return record


def write_receipt(home: Path, record: InstallRecord) -> None:
    atomic_json(
        home / RECEIPT,
        {**record, "files": {name: asdict(entry) for name, entry in record["files"].items()}},
    )
