"""Git diff parsing and verified diff/source loading."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any, Literal

from factory import file_reader
from factory.review.protocol.contracts import (
    feature_source_errors,
    valid_scope_path,
)
from factory.review.source_lines import source_lines

BINARY_NOTICE = "Binary files differ"


def decode_git_path(value: str) -> str:
    output = bytearray()
    index = 0
    while index < len(value):
        escaped = value[index : index + 4]
        if len(escaped) == 4 and escaped[0] == "\\" and re.fullmatch(r"\\[0-7]{3}", escaped):
            output.append(int(escaped[1:], 8))
            index += 4
        elif value[index] == "\\" and index + 1 < len(value):
            escapes = {
                "a": 7,
                "b": 8,
                "t": 9,
                "n": 10,
                "v": 11,
                "f": 12,
                "r": 13,
                '"': 34,
                "\\": 92,
            }
            escaped_char = value[index + 1]
            if escaped_char not in escapes:
                raise ValueError("diff: unsupported Git path escape")
            output.append(escapes[escaped_char])
            index += 2
        else:
            output.extend(value[index].encode("utf-8"))
            index += 1
    return output.decode("utf-8")


def _read_operation_metadata(line: str, metadata: dict[str, str]) -> None:
    for field in (
        "old mode",
        "new mode",
        "rename from",
        "rename to",
        "deleted file mode",
        "new file mode",
    ):
        if line.startswith(field + " "):
            if field in metadata:
                raise ValueError("diff: duplicate operation metadata")
            value = line[len(field) + 1 :]
            if field.startswith("rename"):
                if value.startswith('"'):
                    if not value.endswith('"'):
                        raise ValueError("diff: malformed quoted rename path")
                    value = value[1:-1]
                value = decode_git_path(value)
            metadata[field] = value
            break


def _read_header(line: str) -> tuple[str, str]:
    same_path = re.fullmatch(r'diff --git (?P<q>"?)a/(.*)(?P=q) (?P=q)b/\2(?P=q)', line)
    if same_path:
        old, new = "a/" + same_path[2], "b/" + same_path[2]
    else:
        match = re.fullmatch(
            r'diff --git ("(?:[^"\\]|\\.)*"|a/.*) ("(?:[^"\\]|\\.)*"|b/.*)',
            line,
        )
        if match is None:
            raise ValueError("diff: malformed file header")
        old, new = (value[1:-1] if value.startswith('"') else value for value in match.groups())
    if not old.startswith("a/") or not new.startswith("b/"):
        raise ValueError("diff: malformed file header")
    return decode_git_path(old[2:]), decode_git_path(new[2:])


def parse_diff(diff: str) -> dict[str, Any]:
    added: set[tuple[str, int]] = set()
    deleted: set[tuple[str, int]] = set()
    binary: set[str] = set()
    operations: dict[str, list[dict[str, str]]] = {}
    sections: dict[str, list[str]] = {}
    current: str | None = None
    previous: str | None = None
    metadata: dict[str, str] = {}

    def finish_section() -> None:
        if current is None:
            return
        records: list[dict[str, str]] = []
        if "old mode" in metadata or "new mode" in metadata:
            old_mode, new_mode = metadata.get("old mode"), metadata.get("new mode")
            if (
                not re.fullmatch(r"[0-7]{6}", old_mode or "")
                or not re.fullmatch(r"[0-7]{6}", new_mode or "")
                or old_mode == new_mode
            ):
                raise ValueError("diff: incomplete or invalid mode change")
            assert old_mode is not None and new_mode is not None
            records.append({"operation": "mode", "old_mode": old_mode, "new_mode": new_mode})
        if "rename from" in metadata or "rename to" in metadata:
            old_path, new_path = metadata.get("rename from"), metadata.get("rename to")
            if (
                not valid_scope_path(old_path)
                or not valid_scope_path(new_path)
                or old_path != previous
                or new_path != current
                or old_path == new_path
            ):
                raise ValueError("diff: incomplete or inconsistent rename")
            assert old_path is not None and new_path is not None
            records.append({"operation": "rename", "old_path": old_path, "new_path": new_path})
        presence = [
            kind
            for kind, field in (("remove", "deleted file mode"), ("create", "new file mode"))
            if field in metadata
        ]
        if presence:
            field = "deleted file mode" if presence[0] == "remove" else "new file mode"
            if (
                len(presence) != 1
                or previous != current
                or records
                or not re.fullmatch(r"[0-7]{6}", metadata[field])
                or (presence[0] == "remove" and section_added)
                or (presence[0] == "create" and section_deleted)
            ):
                raise ValueError("diff: invalid file creation or deletion")
        sections.setdefault(current, []).extend(presence or ["edit"])
        operations.setdefault(current, []).extend(records)

    old_line: int | None = None
    new_line: int | None = None
    section_added = section_deleted = False
    for physical in source_lines(diff):
        line = physical.removesuffix("\r")
        if line.startswith("diff --git "):
            finish_section()
            # Git leaves spaces unquoted in file headers. Extended rename headers
            # below must still match both paths before they can prove an operation.
            previous, current = _read_header(line)
            if not valid_scope_path(previous) or not valid_scope_path(current):
                raise ValueError("diff: invalid file path")
            metadata = {}
            old_line = new_line = None
            section_added = section_deleted = False
            continue
        if current is None:
            continue
        if old_line is None and new_line is None:
            _read_operation_metadata(line, metadata)
        if line.startswith("Binary files ") or line == "GIT binary patch":
            binary.add(current)
            continue
        match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if match:
            old_line, new_line = int(match.group(1)), int(match.group(2))
            continue
        if old_line is None or new_line is None or line.startswith("\\ No newline"):
            continue
        if line.startswith("+"):
            section_added = True
            added.add((current, new_line))
            new_line += 1
        elif line.startswith("-"):
            section_deleted = True
            deleted.add((current, old_line))
            old_line += 1
        else:
            old_line += 1
            new_line += 1
    finish_section()
    if any(len(items) > 1 and items != ["remove", "create"] for items in sections.values()):
        raise ValueError("diff: duplicate file section")
    return {
        "paths": sorted(sections),
        "sections": sections,
        "new": added,
        "old": deleted,
        "binary": binary,
        "file_operations": operations,
    }


def patch_bytes(manifest: dict[str, Any]) -> bytes:
    if local := manifest.get("local_snapshot"):
        return base64.b64decode(local["diff_base64"], validate=True)
    if "diff_base64" in manifest:
        return base64.b64decode(manifest["diff_base64"], validate=True)
    if file := manifest.get("diff_file"):
        return file_reader.read_bytes(Path(file))
    return b""


def patch_text(manifest: dict[str, Any], *, only: set[str] | None = None) -> str:
    """Render review material. Replay and verification consume patch_bytes directly."""
    text = patch_bytes(manifest).decode("utf-8", errors="replace")
    if only is None and "\nGIT binary patch" not in text:
        return text
    result = []
    append = only is None
    for line in StringIO(text):
        if line.startswith("diff --git "):
            old, new = _read_header(line.rstrip("\r\n"))
            append = only is None or old in only or new in only
        if append and line.rstrip("\r\n") == "GIT binary patch":
            result.append(BINARY_NOTICE + "\n")
            append = False
        if append:
            result.append(line)
    return "".join(result)


type SourceReader = Callable[[str, Literal["old", "new"]], str]


def load_diff_context(
    manifest: dict[str, Any], *, read_source: SourceReader | None = None
) -> tuple[dict[str, Any], list[str]]:
    reader = {"read_source": read_source} if read_source is not None else {}
    if manifest.get("mode") == "feature":
        return {
            "paths": manifest.get("scope_files", []),
            "new": set(),
            "old": set(),
            "binary": set(),
            "feature_sources_valid": not feature_source_errors(manifest),
            **reader,
        }, []
    try:
        local = manifest.get("local_snapshot")
        diff_bytes = patch_bytes(manifest)
        errors = []
        if hashlib.sha256(diff_bytes).hexdigest() != manifest.get("diff_sha256"):
            errors.append("diff: sha256 mismatch")
        context = parse_diff(
            diff_bytes.decode(
                "utf-8", errors="replace" if local or "selection" in manifest else "strict"
            )
        )
        rows = manifest.get("selection")
        if rows is None:
            consistent = context["paths"] == manifest.get("scope_files")
        else:
            required = {row["new"] or row["old"] for row in rows if row["role"] != "excluded"}
            consistent = required <= set(context["paths"]) <= set(manifest["scope_files"])
        if not consistent:
            errors.append("diff: paths do not equal manifest scope")
        if errors:
            return {"paths": [], "new": set(), "old": set(), "binary": set()}, errors
        return {**context, **reader}, errors
    except (KeyError, OSError, UnicodeError, ValueError) as exc:
        return {"paths": [], "new": set(), "old": set(), "binary": set()}, [f"diff: {exc}"]
