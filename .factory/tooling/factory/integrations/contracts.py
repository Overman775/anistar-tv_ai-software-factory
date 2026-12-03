"""Data and adapter contracts for factory-owned integration maintenance."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from factory.project.profile_io import parse_yaml
from factory.validation import validation_message

ID = re.compile(r"[a-z0-9][a-z0-9-]*")
type Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
type Version = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+!-]*$")]
type HookPhase = Literal["preinstall", "install", "postinstall"]


def component_local_entry(name: str) -> bool:
    folded = name.casefold()
    return folded in {"installed", ".maintenance.lock", ".skill-links.json"} or folded.startswith(
        (".backup-", ".transaction-")
    )


class IntegrationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(Record):
    repository: str | None = None
    package: str | None = None
    version: Version | None = None
    commit: Commit | None = None

    @model_validator(mode="after")
    def check_pin(self) -> Self:
        if not (self.repository or self.package):
            raise ValueError("source requires a repository or package")
        if self.repository and not self.commit:
            raise ValueError("source.repository requires a full commit SHA")
        if self.package and not self.version:
            raise ValueError("source.package requires a pinned version")
        return self

    @property
    def revision(self) -> str:
        return self.version or self.commit or ""

    @property
    def target(self) -> str:
        if self.version and self.commit:
            return f"{self.version}@{self.commit}"
        return self.revision


class Skill(Record):
    path: str
    visible: bool

    @model_validator(mode="after")
    def check_path(self) -> Self:
        path = PurePosixPath(self.path)
        if (
            not self.path
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in self.path
            or ":" in self.path
            or "\0" in self.path
        ):
            raise ValueError("skill.path requires a relative repository path")
        return self


class Card(Record):
    source: Source
    skill: Skill | None = None
    hooks: Hooks | None = None


class Hooks(Record):
    preinstall: str | None = None
    install: str | None = None
    postinstall: str | None = None

    @field_validator("preinstall", "install", "postinstall")
    @classmethod
    def relative_script(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = PurePosixPath(value)
        if (
            path.is_absolute()
            or path.suffix != ".py"
            or ".." in path.parts
            or any(character in value for character in ("\\", ":", "\0"))
            or component_local_entry(path.parts[0])
        ):
            raise ValueError("Hook requires a relative Python script inside the component.")
        return path.as_posix()

    def paths(self) -> dict[HookPhase, str]:
        specified: dict[HookPhase, str | None] = {
            "preinstall": self.preinstall,
            "install": self.install,
            "postinstall": self.postinstall,
        }
        return {phase: path for phase, path in specified.items() if path is not None}


class HookIdentity(Record):
    path: str
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Installed(Record):
    source: Source
    skill_path: str | None
    files: dict[str, str]
    hooks: dict[HookPhase, HookIdentity] = Field(default_factory=dict)


@dataclass(frozen=True)
class Edit:
    """An owned file replacement to commit only after the candidate passes."""

    path: Path
    content: bytes
    field: str
    conflict: bool = False
    expected: bytes | None = None


@dataclass(frozen=True)
class Backend:
    # destination is initially empty. Pass the current and target cards. Edits refer to paths inside project root.
    stage: Callable[[Path, Card, Card, Path], tuple[Edit, ...]]
    check: Callable[[Path, Card, Path], dict[str, str]]
    migrate: Callable[[Path], tuple[Edit, ...]] | None = None
    available: Callable[[Source], Source | None] | None = None
    skill_directory: Callable[[Path], Path] | None = None
    validate_hook_install: Callable[[Card], None] | None = None
    protected_stage_files: tuple[str, ...] = ()


def local_directory(project: Path, *parts: str) -> Path:
    path = project
    for part in parts:
        path /= part
        if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_dir()):
            raise IntegrationError(
                "integration_path", f"Expected a project-local directory at {path}."
            )
    return path


def load_card(path: Path) -> Card:
    if path.is_symlink() or path.is_junction():
        raise IntegrationError("integration_path", f"Expected a regular card at {path}.")
    try:
        return Card.model_validate(parse_yaml(path.read_bytes()))
    except ValidationError as exc:
        raise IntegrationError(
            "integration_card", validation_message(str(path), exc, TypeAdapter(Card))
        ) from None
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise IntegrationError(
            "integration_card", f"Cannot read integration card at {path}: {type(exc).__name__}."
        ) from None
