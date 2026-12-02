"""Accepted Review access policy, applied before assigning test roles."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Literal

from factory import file_reader
from factory.project.profile_io import parse_yaml, safe_path

FILTER_FILE = "review-filters.yaml"
RULES_DIRECTORY = "review-rules"
PUBLIC_DOTENV = {".env.example", ".env.sample", ".env.template"}
Reader = Callable[[str], bytes | None]
Role = Literal["main", "test", "excluded"]


def _character_class(lower: str, position: int) -> tuple[str, int]:
    end = position
    parts = []
    if lower[end : end + 1] in {"!", "^"}:
        parts.append("^")
        end += 1
    first = end
    while end < len(lower) and lower[end] != "]":
        char = lower[end]
        if char == "\\" and end + 1 < len(lower):
            end += 1
            parts.append(re.escape(lower[end]))
        else:
            parts.append(char if char == "-" else re.escape(char))
        end += 1
    if end == first or end == len(lower):
        raise ValueError("incomplete or empty character class")
    return "[" + "".join(parts) + "]", end + 1


@lru_cache(maxsize=1024)
def compile_glob(pattern: str) -> re.Pattern[str]:
    """Validate classes, braces and escapes before using a path glob."""
    if not pattern.strip() or "\0" in pattern:
        raise ValueError("expected a nonempty glob")
    tokens = []
    braces = 0
    position = 0
    lower = pattern.lower()
    while position < len(lower):
        token = lower[position]
        position += 1
        if token == "\\":
            if position == len(lower):
                raise ValueError("trailing escape")
            tokens.append(re.escape(lower[position]))
            position += 1
        elif token == "[":
            group, position = _character_class(lower, position)
            tokens.append(group)
        elif token == "{":
            braces += 1
            tokens.append("(?:")
        elif token == "}":
            if not braces:
                raise ValueError("unmatched closing brace")
            braces -= 1
            tokens.append(")")
        elif token == "," and braces:
            tokens.append("|")
        elif token == "*":
            start = position - 1
            while position < len(lower) and lower[position] == "*":
                position += 1
            segment = start == 0 or lower[start - 1] == "/"
            recursive = segment and position - start == 2
            if recursive and lower[position : position + 1] == "/":
                tokens.append("(?:[^/]+/)*")
                position += 1
            elif recursive and position == len(lower):
                if tokens and tokens[-1] == "/":
                    tokens.pop()
                    tokens.append("(?:/.*)?")
                else:
                    tokens.append(".*")
            else:
                tokens.append("[^/]*")
        elif token == "?":
            tokens.append("[^/]")
        else:
            tokens.append(re.escape(token))
    if braces:
        raise ValueError("unclosed brace group")
    try:
        return re.compile("".join(tokens), re.DOTALL)
    except re.error as exc:
        raise ValueError(str(exc)) from None


def checked_glob(value: object, location: str) -> re.Pattern[str]:
    if not isinstance(value, str):
        raise ValueError(f"{location}: expected a string glob")
    try:
        return compile_glob(value)
    except ValueError as exc:
        raise ValueError(f"{location}: invalid glob {value!r}: {exc}") from None


def disk_reader(root: Path) -> Reader:
    def read(path: str) -> bytes | None:
        file = safe_path(root, path, exists=False)
        if not file.exists():
            return None
        if not file.is_file():
            raise ValueError(f"Expected a regular file: {path}")
        return file_reader.read_bytes(file)

    return read


@dataclass(frozen=True)
class Patterns:
    exclude_patterns: tuple[str, ...] = ()
    include_patterns: tuple[str, ...] = ()
    secret_patterns: tuple[str, ...] = ()
    test_patterns: tuple[str, ...] = ()


def load_filters(read: Reader, path: str, *, required: bool) -> Patterns:
    raw = read(path)
    if raw is None and not required:
        return Patterns()
    if raw is None:
        raise ValueError(f"Missing Review filter policy: {path}")
    try:
        data = parse_yaml(raw)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None
    names = {field.name for field in fields(Patterns)}
    if not isinstance(data, dict) or data.keys() - names:
        raise ValueError(f"{path}: expected Review filter lists: {', '.join(sorted(names))}")
    values = {}
    for name, items in data.items():
        if not isinstance(items, list):
            raise ValueError(f"{path}: {name} must be a list")
        for index, value in enumerate(items, 1):
            checked_glob(value, f"{path}: {name}[{index}]")
        values[name] = tuple(items)
    return Patterns(**values)


@dataclass(frozen=True)
class Match:
    layer: Literal["factory", "project"]
    list_name: str
    pattern: str


@dataclass(frozen=True)
class PathDecision:
    role: Role
    reason: str
    matches: tuple[Match, ...]
    secret: bool = False


@dataclass(frozen=True)
class PathPolicy:
    factory: Patterns
    project: Patterns

    def classify(self, path: str) -> PathDecision:
        lower = path.lower()
        layers: tuple[tuple[Literal["project", "factory"], Patterns], ...] = (
            ("project", self.project),
            ("factory", self.factory),
        )
        matches = tuple(
            Match(layer, field.name, pattern)
            for layer, filters in layers
            for field in fields(filters)
            for pattern in getattr(filters, field.name)
            if compile_glob(pattern).fullmatch(lower)
        )
        dotenv_exception = (
            PurePosixPath(path).name.lower() in PUBLIC_DOTENV
            and path in self.project.include_patterns
            and not any(character in path for character in "*?{}[]\\")
        )
        blocked = next(
            (
                match
                for match in matches
                if match.list_name == "secret_patterns"
                and not (
                    dotenv_exception and match.layer == "factory" and match.pattern == "**/.env.*"
                )
            ),
            None,
        )
        if blocked:
            return PathDecision("excluded", reason(blocked), matches, secret=True)
        for layer, name in (
            ("project", "exclude_patterns"),
            ("project", "include_patterns"),
            ("factory", "include_patterns"),
            ("factory", "exclude_patterns"),
        ):
            applied = next((m for m in matches if (m.layer, m.list_name) == (layer, name)), None)
            if applied:
                if name == "exclude_patterns":
                    return PathDecision("excluded", reason(applied), matches)
                break
        test = next((m for m in matches if m.list_name == "test_patterns"), None)
        effective = applied or test
        return PathDecision(
            "test" if test else "main",
            reason(effective) if effective else "Default Review scope",
            matches,
        )


def reason(match: Match) -> str:
    return f"{match.layer} {match.list_name}: {match.pattern}"


def load_policy(factory_read: Reader, project_read: Reader, profile: str) -> PathPolicy:
    return PathPolicy(
        load_filters(factory_read, f"{RULES_DIRECTORY}/{FILTER_FILE}", required=True),
        load_filters(
            project_read, str(PurePosixPath(profile).with_name(FILTER_FILE)), required=False
        ),
    )
