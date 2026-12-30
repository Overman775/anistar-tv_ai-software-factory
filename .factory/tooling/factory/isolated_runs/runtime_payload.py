"""Resolve the distribution-owned bytes a detached execution may consume."""

import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from stat import S_IMODE, S_ISREG

import yaml

from factory.install_source import OwnedFile
from factory.installation_receipt import read_receipt
from factory.locations import Installation
from factory.paths import LOCAL_ENGINE, LOCAL_METHOD
from factory.project.profile_io import parse_yaml
from factory.runtime.workflow_config import validate_installed_settings
from factory.runtime.workflow_core import Invalid, digest, graph_identity, require

_ENGINE = Path(LOCAL_ENGINE)
_METHOD_DIRS = frozenset(
    {
        "adapters",
        "contracts",
        "gates",
        "graphs",
        "lessons",
        "licenses",
        "review-rules",
        "roles",
        "skills",
        "workflow",
    }
)
RECEIVER_RUNTIME_MODULES = (
    "receiver.py",
    "receiver_commands.py",
    "receiver_driver.py",
    "receiver_lifecycle.py",
    "receiver_prepare.py",
    "receiver_read.py",
    "receiver_records.py",
    "receiver_reviews.py",
    "receiver_transfer.py",
    "observation_reader.py",
    "observation_stream.py",
    "observation_transport.py",
)
_REQUIRED = frozenset(
    {
        *(
            (_ENGINE / "factory/isolated_runs" / name).as_posix()
            for name in RECEIVER_RUNTIME_MODULES
        ),
        (_ENGINE / "requirements.txt").as_posix(),
        (_ENGINE / "bootstrap.py").as_posix(),
        (LOCAL_METHOD / "graphs/implement.yaml").as_posix(),
    }
)
_INTEGRATIONS = frozenset({"acpx", "ocr"})
_SETTINGS = (LOCAL_METHOD / "factory.yaml").as_posix()
_DETACHED_ENGINE_REQUIREMENTS = frozenset(
    {(_ENGINE / "bin/cli").as_posix(), (_ENGINE / "bin/cli.cmd").as_posix()}
)
_IMAGE_COMMAND = re.compile(r"(?:/[A-Za-z0-9_.+-]+)+")


def detached_runtime_settings(raw: bytes) -> bytes:
    """Export validated execution settings without arbitrary YAML text or connection data."""
    settings = validate_installed_settings(parse_yaml(raw))
    settings.pop("telemetry", None)
    settings.pop("logs", None)
    acpx = settings.get("acpx")
    require(
        acpx is not None and set(acpx["connections"]) == {"image-acp"},
        "Installed container runtime requires the image-acp connection only",
    )
    assert acpx is not None
    connection = acpx["connections"]["image-acp"]
    require(
        not connection.get("args"),
        "Installed container runtime backend arguments belong to the image",
    )
    for command in (acpx["command"], connection["command"]):
        require(
            _IMAGE_COMMAND.fullmatch(command) and ".." not in Path(command).parts,
            "Installed container runtime commands must be absolute executable paths inside the image",
        )
    container = settings["execution"].get("container", {})
    require(
        not container.get("credential_env") and not container.get("codex_auth_file_env"),
        "Installed container runtime does not transfer host credentials",
    )
    settings["source"] = {"kind": "local", "path": "/factory-runtime"}
    return yaml.safe_dump(settings, sort_keys=True).encode()


@dataclass(frozen=True)
class RuntimePayload:
    """Transport files and IDs only. Supply the interpreter, settings and grants separately."""

    files: tuple[OwnedFile, ...]
    graph_sha256: str
    policy_sha256: str
    integrations: tuple[str, ...]
    settings_source: Path | None = None

    @property
    def sha256(self) -> str:
        return graph_identity(
            [
                [asdict(entry) for entry in self.files],
                self.graph_sha256,
                self.policy_sha256,
                list(self.integrations),
            ]
        )

    def verified_files(self, root: Path) -> Iterator[tuple[OwnedFile, bytes]]:
        owned = {entry.path for entry in self.files}
        for directory in (_ENGINE / "factory", *(LOCAL_METHOD / kind for kind in _METHOD_DIRS)):
            scope = root / directory
            require(not scope.is_symlink(), f"Linked detached runtime directory: {directory}")
            for parent, _, names in scope.walk():
                for name in names:
                    path = (parent / name).relative_to(root).as_posix()
                    require(path in owned, f"Unowned detached runtime member: {path}")
        for entry in self.files:
            yield entry, self._content(root, entry)

    def _content(self, root: Path, entry: OwnedFile) -> bytes:
        path = root / entry.path
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise Invalid(f"Missing detached runtime member: {entry.path}") from None
        require(
            path.resolve() == path
            and S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and S_IMODE(info.st_mode) == entry.mode,
            f"Invalid detached runtime member: {entry.path}",
        )
        data = path.read_bytes()
        if root == self.settings_source and entry.path == _SETTINGS:
            data = detached_runtime_settings(data)
        require(digest(data) == entry.sha256, f"Changed detached runtime member: {entry.path}")
        return data


def _selected(name: str, integrations: tuple[str, ...]) -> bool:
    path = Path(name)
    if path.is_relative_to(_ENGINE / "factory") or path in {
        _ENGINE / "requirements.txt",
        _ENGINE / "bootstrap.py",
    }:
        return True
    if not path.is_relative_to(LOCAL_METHOD):
        return False
    parts = path.relative_to(LOCAL_METHOD).parts
    return bool(parts) and (
        parts[0] in _METHOD_DIRS
        or parts == ("project", "project.yaml")
        or (
            len(parts) == 3
            and parts[0] == "integrations"
            and parts[1] in integrations
            and parts[2] == "integration.yaml"
        )
    )


def select_runtime_payload(
    installation: Installation,
    *,
    graph_sha256: str,
    policy_sha256: str,
    integrations: tuple[str, ...],
    include_settings: bool = False,
) -> RuntimePayload:
    require(not installation.is_source, "Detached Runtime requires an installed manifest")
    require(
        set(integrations) <= _INTEGRATIONS and len(set(integrations)) == len(integrations),
        "Detached Runtime integration selection is invalid",
    )
    home = installation.home.directory
    receipt = read_receipt(home)
    require(
        receipt["ready"]
        and not receipt.get("repairing")
        and receipt["directory"] == installation.home.physical_key,
        "Detached Runtime installation is unavailable or has changed",
    )
    members = []
    for name, entry in sorted(receipt["files"].items()):
        path = Path(name)
        require(
            path.parts
            and not path.is_absolute()
            and ".." not in path.parts
            and path.as_posix() == name
            and entry.path == name,
            "Invalid installation manifest path for detached Runtime",
        )
        if (
            _selected(name, integrations)
            or include_settings
            and name in _DETACHED_ENGINE_REQUIREMENTS
        ):
            members.append(entry)
    names = {entry.path for entry in members}
    required = _REQUIRED | {
        (LOCAL_METHOD / "integrations" / name / "integration.yaml").as_posix()
        for name in integrations
    }
    if include_settings:
        required |= _DETACHED_ENGINE_REQUIREMENTS
    require(required <= names, "Detached Runtime manifest is incomplete")
    if include_settings:
        path = installation.method / "factory.yaml"
        info = path.lstat()
        mode = S_IMODE(info.st_mode)
        require(
            path.resolve() == path
            and S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not mode & 0o022,
            "Detached Runtime settings must be a regular Control-owned file",
        )
        members.append(
            OwnedFile(_SETTINGS, mode, digest(detached_runtime_settings(path.read_bytes())))
        )
    return RuntimePayload(
        tuple(members),
        graph_sha256,
        policy_sha256,
        tuple(sorted(integrations)),
        settings_source=home if include_settings else None,
    )
