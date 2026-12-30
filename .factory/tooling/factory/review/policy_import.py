"""Prepare an explicit, source-pinned update of the factory Review policy."""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import ConfigDict, TypeAdapter, with_config

from factory.cli_output import emit_error, emit_json
from factory.paths import FACTORY_ROOT
from factory.project.contracts import Nonblank
from factory.review.path_policy import FILTER_FILE, RULES_DIRECTORY, disk_reader, load_filters
from factory.review.protocol.artifact_io import load_object
from factory.review.review_policy import git, git_reader, method_root

ALLOWLIST = "internal/config/allowlist/"
ORDINARY = ALLOWLIST + "default_exclude_patterns.json"
SECRETS = ALLOWLIST + "default_secret_patterns.json"
BEHAVIOR = "internal/config/template/prompts/behavior_system.md"
TARGET_FILTERS = RULES_DIRECTORY + "/" + FILTER_FILE
TARGET_REVIEWER = "contracts/reviewer.md"


@with_config(ConfigDict(strict=True, extra="forbid"))
class FilterChoice(TypedDict):
    source: Literal[
        "internal/config/allowlist/default_exclude_patterns.json",
        "internal/config/allowlist/default_secret_patterns.json",
    ]
    pattern: Nonblank
    destination: Literal["exclude_patterns", "secret_patterns", "test_patterns"]
    reason: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class TextChoice(TypedDict):
    source: Literal["internal/config/template/prompts/behavior_system.md"]
    section: Literal["Investigation protocol", "Conditional investigation rules"]
    upstream_sha256: Nonblank
    current_local: Nonblank
    accepted_adaptation: Nonblank
    reason: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ImportSelection(TypedDict):
    revision: Nonblank
    filters: NotRequired[list[FilterChoice]]
    text: NotRequired[list[TextChoice]]


SELECTION = TypeAdapter(ImportSelection)


def _known_masks(data: bytes | None) -> set[str]:
    value = json.loads(data or b"null")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Upstream Review mask source should be an array of strings")
    return set(value)


def _filters(current: str, choices: list[FilterChoice], source: Path, revision: str) -> str:
    current_policy = load_filters(lambda _: current.encode(), FILTER_FILE, required=True)
    categorized = {
        mask: category
        for category in ("exclude_patterns", "test_patterns", "secret_patterns", "include_patterns")
        for mask in getattr(current_policy, category)
    }
    read = git_reader(source, revision)
    lists = {name: _known_masks(read(name)) for name in {item["source"] for item in choices}}
    result = current
    for item in choices:
        source_file, pattern, destination = item["source"], item["pattern"], item["destination"]
        if pattern not in lists[source_file]:
            raise ValueError(f"Unrecognized upstream mask: {pattern}")
        if (source_file == SECRETS) != (destination == "secret_patterns"):
            raise ValueError(f"Invalid assignment of upstream mask: {pattern}")
        existing = categorized.get(pattern)
        if existing is not None:
            if existing != destination:
                raise ValueError(f"Existing mask belongs to {existing}: {pattern}")
            continue
        marker = f"{destination}:\n"
        if result.count(marker) != 1:
            raise ValueError(f"Expand the factory {destination} list before importing")
        line = f"  # Accepted from {source_file} at {revision}\n  - {json.dumps(pattern)}\n"
        result = result.replace(marker, marker + line)
        categorized[pattern] = destination
    load_filters(lambda _: result.encode(), FILTER_FILE, required=True)
    return result


def _text(current: str, choices: list[TextChoice], source: Path, revision: str) -> str:
    from hashlib import sha256

    read = git_reader(source, revision)
    source_text = (read(BEHAVIOR) or b"").decode("utf-8")
    result = current
    for item in choices:
        section = re.search(
            rf"^# {re.escape(item['section'])}\n(.+?)(?=^# |\Z)",
            source_text,
            flags=re.MULTILINE | re.DOTALL,
        )
        if section is None or sha256(section[1].encode()).hexdigest() != item["upstream_sha256"]:
            raise ValueError(f"Upstream Review section digest differs: {item['section']}")
        original, adaptation = item["current_local"], item["accepted_adaptation"]
        if adaptation in result and (
            original not in result
            or (
                original in adaptation
                and all(original not in part for part in result.split(adaptation))
            )
        ):
            continue
        if original not in result or result.count(original) != 1:
            raise ValueError(f"Current local adaptation differs: {item['section']}")
        result = result.replace(original, adaptation)
    return result


def prepare(root: Path, source: Path, raw: dict[str, Any]) -> dict[str, Any]:
    selection = SELECTION.validate_python(raw)
    revision = selection["revision"]
    if not re.fullmatch(r"[0-9a-f]{40,64}", revision) or (
        git(source, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        .decode()
        .strip()
        != revision
    ):
        raise ValueError("Use a full upstream commit SHA")
    read = git_reader(source, revision)
    current = disk_reader(root)
    license_bytes = current("licenses/open-code-review/LICENSE")
    if license_bytes is None or license_bytes != read("LICENSE"):
        raise ValueError("Upstream license differs from the factory's accepted copy")
    changed = {}
    if filters := selection.get("filters"):
        raw_filters = current(TARGET_FILTERS)
        if raw_filters is None:
            raise ValueError(f"Missing accepted Review material: {TARGET_FILTERS}")
        before = raw_filters.decode("utf-8")
        changed[TARGET_FILTERS] = (before, _filters(before, filters, source, revision))
    if choices := selection.get("text"):
        raw_contract = current(TARGET_REVIEWER)
        if raw_contract is None:
            raise ValueError(f"Missing accepted Review material: {TARGET_REVIEWER}")
        before = raw_contract.decode("utf-8")
        changed[TARGET_REVIEWER] = (before, _text(before, choices, source, revision))
    sections: list[str] = []
    for target, (before, after) in changed.items():
        if before != after:
            filename = ".factory/" + target
            sections.extend(
                difflib.unified_diff(
                    before.splitlines(True),
                    after.splitlines(True),
                    "a/" + filename,
                    "b/" + filename,
                )
            )
    return {"revision": revision, "selection": selection, "patch": "".join(sections)}


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--upstream", required=True, type=Path, help="Local upstream Git checkout")
    parser.add_argument(
        "--selection", required=True, type=Path, help="Reviewed import selection JSON"
    )
    return parser


def run(args: argparse.Namespace) -> int:
    try:
        root = method_root(Path.cwd(), FACTORY_ROOT)
        emit_json(prepare(root, args.upstream, load_object(args.selection)))
        return 0
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        emit_error("review_policy_import", str(exc))
        return 1
