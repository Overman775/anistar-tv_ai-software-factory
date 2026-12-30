"""Controller-owned sandbox targets and connection material."""

import ipaddress
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory.environment import settings
from factory.project.profile_io import parse_yaml
from factory.runtime.workflow_core import Invalid, digest

QUALIFICATION_ORIGIN = "https://127.0.0.1:8443"
_ALIAS_FILE = "hosts.local.yaml"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
type ConnectionKey = tuple[str, str, str | None]


class SandboxQualificationProfile(BaseModel):
    """Controller-owned inputs for the dedicated local qualification."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    exchange_root: str
    image: str
    image_id: str
    codex_lease: str | None = None


class HostTarget(BaseModel):
    """Private immutable binding; store a key reference, never the key."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    origin: str = Field(repr=False)
    key_env: str = Field(repr=False)
    ca_path: str | None = Field(default=None, repr=False)
    egress_targets: tuple[str, ...] = Field(default=(), repr=False)
    provider: Literal["opensandbox"] = "opensandbox"
    qualification: SandboxQualificationProfile | None = Field(default=None, repr=False)

    @property
    def server(self) -> str:
        return f"{self.provider}:{self.origin}"

    @property
    def connection(self) -> ConnectionKey:
        return self.server, self.key_env, self.ca_path


class _HostEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    provider: Literal["opensandbox"]
    endpoint: str
    api_key_env: str
    ca_file: str | None = None
    max_containers: object = None
    egress_targets: list[str] = Field(default_factory=list)
    qualification: SandboxQualificationProfile | None = None


@dataclass(frozen=True)
class ConnectionMaterial:
    api_key: str = field(repr=False)
    tls: ssl.SSLContext = field(repr=False)
    generation: str = field(repr=False)


@dataclass(frozen=True)
class HostCapacity:
    maximum: int | None = None
    invalid: bool = False


def _hostname(name: str) -> str:
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        dns = name.encode("idna").decode("ascii").lower()
        if len(dns) > 253 or not all(_DNS_NAME.fullmatch(label) for label in dns.split(".")):
            raise ValueError("Invalid hostname") from None
        return dns
    if address.version == 4:
        return str(address)
    if getattr(address, "scope_id", None) is not None:
        raise ValueError("Invalid IPv6 zone")
    return f"[{address}]"


def _origin(value: str) -> str:
    try:
        if any(character.isspace() or ord(character) < 32 for character in value):
            raise ValueError
        if "?" in value or "#" in value or "\\" in value or "%" in value:
            raise ValueError
        uri = urlsplit(value)
        if (
            uri.scheme != "https"
            or not uri.hostname
            or uri.username is not None
            or uri.path not in ("", "/")
            or uri.netloc.endswith(":")
            or uri.port == 0
        ):
            raise ValueError
        if uri.netloc.startswith("["):
            if re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", uri.netloc) is None:
                raise ValueError
        elif re.fullmatch(r"[^:]+(?::[0-9]+)?", uri.netloc) is None:
            raise ValueError
        host = _hostname(uri.hostname)
        port = f":{uri.port}" if uri.port not in (None, 443) else ""
        return f"https://{host}{port}"
    except ValueError:
        raise Invalid("Sandbox host endpoint must be an HTTPS origin") from None


def _ca_path(directory: Path, value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts:
        raise Invalid("Sandbox CA must be relative to the local hosts registry")
    try:
        candidate = (directory / path).resolve()
    except OSError, RuntimeError, ValueError:
        raise Invalid("Invalid sandbox CA path") from None
    if not candidate.is_relative_to(directory) or candidate == directory:
        raise Invalid("Sandbox CA must remain inside the controlling .factory directory")
    return candidate


def _factory_directory(root: Path) -> Path:
    directory = root.resolve() / ".factory"
    if directory.is_symlink():
        raise Invalid("The controlling .factory directory may not be a symlink")
    return directory


def _egress_targets(values: list[str], entries: dict[str, object]) -> tuple[str, ...]:
    management_hosts = {
        urlsplit(origin).hostname
        for entry in entries.values()
        if (origin := _entry_origin(entry)) is not None
    }
    targets: list[str] = []
    for value in values:
        try:
            target = _hostname(value)
            labels = target.split(".")
            if len(labels) < 2 or not labels[-1][0].isalpha() or target in targets:
                raise ValueError
        except ValueError:
            raise Invalid(
                "Sandbox egress targets must be unique fully qualified DNS names"
            ) from None
        if target in management_hosts:
            raise Invalid("Sandbox egress cannot include an OpenSandbox management host")
        targets.append(target)
    return tuple(targets)


def _entries(directory: Path) -> dict[str, object]:
    try:
        registry = directory / _ALIAS_FILE
        if registry.is_symlink() or not registry.is_file():
            raise ValueError
        data = parse_yaml(registry.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"hosts"}:
            raise ValueError
        hosts = data["hosts"]
        if not isinstance(hosts, dict):
            raise ValueError
        return dict(hosts)
    except OSError, ValueError:
        raise Invalid("Invalid or missing local sandbox hosts registry") from None


def select_host(root: Path, name: str) -> HostTarget:
    directory = _factory_directory(root)
    entries = _entries(directory)
    return _target(directory, entries, name)


def _target(directory: Path, entries: dict[str, object], name: str) -> HostTarget:
    if name not in entries:
        raise Invalid("Unknown sandbox host. Select a name from the local hosts registry.")
    raw = entries[name]
    if isinstance(raw, dict) and raw.get("provider") == "kubernetes-sandbox":
        raise Invalid("Direct KubernetesSandbox is not supported")
    try:
        config = _HostEntry.model_validate(raw)
    except ValidationError:
        raise Invalid("Invalid selected sandbox host configuration") from None
    if not _ENV_NAME.fullmatch(config.api_key_env):
        raise Invalid("Invalid key reference for selected sandbox host")
    origin = _origin(config.endpoint)
    if any(
        other != name and _entry_origin(candidate) == origin for other, candidate in entries.items()
    ):
        raise Invalid("Each sandbox server must have a unique normalized origin")
    ca = None
    if config.ca_file is not None:
        ca = _ca_path(directory, config.ca_file).relative_to(directory).as_posix()
    if config.qualification is not None and (origin != QUALIFICATION_ORIGIN or ca is None):
        raise Invalid("OpenSandbox qualification requires the dedicated local HTTPS server and CA")
    return HostTarget(
        name=name,
        origin=origin,
        key_env=config.api_key_env,
        ca_path=ca,
        egress_targets=_egress_targets(config.egress_targets, entries),
        qualification=config.qualification,
    )


def validate_host_example(file: Path, data: dict[str, object]) -> None:
    entries = data.get("hosts")
    if set(data) != {"hosts"} or not isinstance(entries, dict) or not entries:
        raise Invalid("The sandbox hosts example must contain named entries")
    for name, entry in entries.items():
        _target(file.parent, entries, name)
        if isinstance(entry, dict) and "max_containers" in entry:
            limit = entry["max_containers"]
            if type(limit) is not int or limit < 1:
                raise Invalid("The sandbox hosts example has an invalid max_containers")


def configured_targets(root: Path) -> list[HostTarget]:
    directory = _factory_directory(root)
    if not (directory / _ALIAS_FILE).exists():
        return []
    entries = _entries(directory)
    targets = []
    for name in entries:
        try:
            target = _target(directory, entries, name)
        except Invalid:
            continue
        targets.append(target)
    return targets


def control_key_names(root: Path) -> set[str]:
    entries = _entries(_factory_directory(root))
    names: set[str] = set()
    for entry in entries.values():
        if isinstance(entry, dict) and isinstance(key := entry.get("api_key_env"), str):
            names.add(key)
    return names


def _entry_origin(raw: object) -> str | None:
    if not isinstance(raw, dict) or raw.get("provider") != "opensandbox":
        return None
    endpoint = raw.get("endpoint")
    if not isinstance(endpoint, str):
        return None
    try:
        return _origin(endpoint)
    except Invalid:
        return None


def capacities(root: Path) -> dict[str, HostCapacity]:
    directory = _factory_directory(root)
    if not (directory / _ALIAS_FILE).exists():
        return {}
    result: dict[str, HostCapacity] = {}
    for entry in _entries(directory).values():
        origin = _entry_origin(entry)
        if origin is None:
            continue
        server = f"opensandbox:{origin}"
        assert isinstance(entry, dict)
        if server in result:
            result[server] = HostCapacity(invalid=True)
        elif "max_containers" not in entry:
            result[server] = HostCapacity()
        else:
            raw = entry["max_containers"]
            result[server] = (
                HostCapacity(raw) if type(raw) is int and raw > 0 else HostCapacity(invalid=True)
            )
    return result


def connection_material(root: Path, target: HostTarget) -> ConnectionMaterial:
    directory = _factory_directory(root)
    pem = ""
    try:
        if target.ca_path is None:
            tls = ssl.create_default_context()
        else:
            path = _ca_path(directory, target.ca_path)
            if not path.is_file():
                raise ValueError
            pem = path.read_text(encoding="ascii")
            tls = ssl.create_default_context(cadata=pem)
    except OSError, ValueError:
        raise Invalid("Cannot load the selected sandbox host CA PEM") from None
    try:
        key = settings().get(target.key_env)
        if key is None:
            env = directory / ".env"
            if env.is_symlink() or (env.exists() and not env.is_file()):
                raise ValueError
            key = settings(env if env.is_file() else None).get(target.key_env)
    except OSError, ValueError:
        raise Invalid("Cannot read credentials for the selected sandbox host") from None
    if key is None or not key.strip():
        raise Invalid("Set the selected sandbox host API key on the controller")
    generation = digest((digest(key.encode("utf-8")) + digest(pem.encode("ascii"))).encode("ascii"))
    return ConnectionMaterial(key, tls, generation)
