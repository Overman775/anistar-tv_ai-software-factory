"""Decide whether this checkout may collect or deliver external traces and logs."""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from factory import file_reader
from factory.database.sqlite.adapter import installed_method
from factory.environment import settings
from factory.project.profile_io import parse_yaml
from factory.runtime.observability.configuration import ExportSettings, TelemetrySettings
from factory.runtime.workflow_core import relative

_POLICY = TypeAdapter[ExportSettings](ExportSettings)
type Signal = Literal["telemetry", "logs"]


@dataclass(frozen=True)
class DeliveryScope:
    """An installed sender's selected profile and live authorization check."""

    project: str
    authorize: Callable[[], None]


@lru_cache(maxsize=1)
def _configured(raw: bytes) -> ExportSettings:
    data = parse_yaml(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid factory configuration")
    config = _POLICY.validate_python(data)
    if not config.get("telemetry", {}).get("enabled"):
        config.pop("telemetry", None)
    if not config.get("logs", {}).get("enabled"):
        config.pop("logs", None)
    return config


def development_install() -> bool:
    marker = Path(sys.prefix) / ".factory-ready.json"
    try:
        raw = file_reader.read_text(marker, encoding="utf-8")
    except FileNotFoundError:
        return False
    identity = json.loads(raw)
    return not isinstance(identity, dict) or identity.get("development") is not False


def collection_available() -> bool:
    return settings().get("OTEL_SDK_DISABLED", "").lower() != "true" and not development_install()


def active_settings(root: Path) -> ExportSettings:
    if not collection_available():
        return {}
    try:
        raw = file_reader.read_bytes(relative(settings_directory(root), "factory.yaml"))
    except FileNotFoundError:
        return {}
    return _configured(raw)


def settings_directory(root: Path) -> Path:
    return installed_method(root) or root / ".factory"


def submitted_collection(raw: bytes) -> bool:
    """Read the same validated input as submission, without resolving receiver secrets."""
    try:
        return collection_available() and "telemetry" in _configured(raw)
    except OSError, ValueError:
        return False


def collection_at(path: Path) -> bool:
    try:
        return submitted_collection(file_reader.read_bytes(path))
    except OSError, ValueError:
        return False


def enabled(root: Path) -> bool:
    """An invalid external receiver must never interrupt local work."""
    return signal_settings(root, "telemetry") is not None


def logs_settings(root: Path) -> TelemetrySettings | None:
    """Decide log eligibility at emission."""
    return signal_settings(root, "logs")


def signal_settings(root: Path, signal: Signal) -> TelemetrySettings | None:
    try:
        config = active_settings(root)
        return config.get("telemetry") if signal == "telemetry" else config.get("logs")
    except OSError, ValueError:
        return None
