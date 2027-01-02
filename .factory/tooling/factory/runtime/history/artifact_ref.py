"""Immutable reference to evidence for a run."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import TypeAdapter
from typing_extensions import TypedDict

from factory.review.protocol.shapes import LocalFileSides
from factory.runtime.workflow_core import acceptance_guard, require


@dataclass(frozen=True)
class Artifact:
    name: str
    kind: str
    source: bytes | Path
    node: str | None = None
    dispatch: str | None = None
    expected: str | None = None
    document: object = None


# Live collection holds a single small page. A stopped source may send a larger
# original separately, subject to the transport's own size and time limits.
ARTIFACT_PAGE_ITEMS = 32
ARTIFACT_PAGE_BYTES = 256 * 1024
ARTIFACT_CHUNK_BYTES = 32 * 1024
_SQLITE_INTEGER_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class Descriptor:
    path: str
    kind: str
    node_id: str | None
    dispatch_id: str | None
    sha256: str
    document_id: str | None
    size: int

    def logical(self) -> list[object]:
        return [
            self.path,
            self.kind,
            self.node_id,
            self.dispatch_id,
            self.sha256,
            self.document_id,
            self.size,
        ]

    def validate(self, run_id: str) -> None:
        path = self.path
        require(type(path) is str, "Invalid artifact path type")
        logical = PurePosixPath(path)
        require(
            logical.as_posix() == path
            and not {"..", ".git"}.intersection(logical.parts)
            and "\\" not in path
            and not any(ord(character) < 32 for character in path)
            and len(path.encode()) <= 4096
            and (
                path.startswith(f".factory/memory/history/{run_id}/")
                or (
                    logical.parent == PurePosixPath(".factory/memory/state")
                    and logical.name.startswith(run_id + "-")
                )
            ),
            "Invalid artifact path or run owner",
        )
        require(
            type(self.kind) is str
            and self.kind
            in {
                "attachment",
                "check",
                "check-evidence",
                "inline-packet",
                "packet",
                "report",
                "stderr",
                "stdout",
                "submission",
                "transport",
                "usage",
            }
            and (
                self.node_id is None
                or (type(self.node_id) is str and 0 < len(self.node_id.encode()) <= 1024)
            )
            and (self.dispatch_id is None or _hex_id(self.dispatch_id, 32))
            and _hex_id(self.sha256, 64)
            and (self.document_id is None or _hex_id(self.document_id, 64))
            and type(self.size) is int
            and 0 <= self.size <= _SQLITE_INTEGER_MAX,
            "Invalid artifact descriptor",
        )
        if self.kind in {"report", "packet", "inline-packet", "submission"}:
            require(
                self.document_id and self.node_id and self.dispatch_id,
                "Structured artifact is missing its document or dispatch reference",
            )


class BinaryEvidence(TypedDict):
    directory: str
    files: dict[str, LocalFileSides]


_BINARY_EVIDENCE = TypeAdapter[BinaryEvidence](BinaryEvidence)


def binary_directory(run: str) -> str:
    return f".factory/memory/history/{run}/judge"


def binary_references(run: str, packet: object) -> dict[str, str]:
    evidence = packet.get("judge_evidence") if isinstance(packet, dict) else None
    if not isinstance(evidence, dict) or "binary" not in evidence:
        return {}
    manifest = acceptance_guard(_BINARY_EVIDENCE.validate_python, evidence["binary"])
    directory = binary_directory(run)
    require(manifest["directory"] == directory, "Wrong binary attachment directory")
    return {
        f"{directory}/{side['sha256']}": side["sha256"]
        for sides in manifest["files"].values()
        for side in (sides["old"], sides["new"])
        if side is not None
    }


def verify_attachments(references: Mapping[str, str], inventory: Mapping[str, Descriptor]) -> None:
    for name, checksum in references.items():
        item = inventory.get(name)
        require(
            item is not None
            and item.kind == "attachment"
            and item.sha256 == checksum
            and item.node_id is None
            and item.dispatch_id is None
            and item.document_id is None,
            f"Missing or changed binary attachment: {name}",
        )


def _hex_id(value: str, length: int) -> bool:
    return (
        type(value) is str
        and len(value) == length
        and re.fullmatch(r"[0-9a-f]+", value) is not None
    )


@dataclass(frozen=True)
class ArtifactEntry:
    ordinal: int
    descriptor: Descriptor


@dataclass(frozen=True)
class ArtifactRange:
    start: int
    until: int
    limit: int = ARTIFACT_PAGE_ITEMS
    byte_limit: int = ARTIFACT_PAGE_BYTES

    def validate(self) -> None:
        require(
            all(
                type(value) is int
                for value in (self.start, self.until, self.limit, self.byte_limit)
            )
            and 0 <= self.start <= self.until <= _SQLITE_INTEGER_MAX
            and 0 < self.limit <= ARTIFACT_PAGE_ITEMS
            and 0 < self.byte_limit <= _SQLITE_INTEGER_MAX,
            "Invalid artifact collection range or budget",
        )

    def validate_closed(self) -> None:
        """A sealed range must fit in one page, except for a single large original."""
        self.validate()
        require(
            self.until - self.start == self.limit
            and (self.limit == 1 or self.byte_limit <= ARTIFACT_PAGE_BYTES),
            "Invalid terminal artifact range or budget",
        )


@dataclass(frozen=True)
class ArtifactPage:
    run_id: str
    window: ArtifactRange
    head: int
    entries: tuple[ArtifactEntry, ...]

    @property
    def end(self) -> int:
        return self.window.start + len(self.entries)

    def validate(self) -> None:
        self.window.validate()
        require(
            type(self.head) is int
            and type(self.entries) is tuple
            and self.end <= self.window.until <= self.head <= _SQLITE_INTEGER_MAX
            and len(self.entries) <= self.window.limit
            and (self.entries or self.window.start == self.window.until),
            "Invalid artifact page range",
        )
        validate_entries(self.entries, self.run_id, start=self.window.start)
        require(
            sum(entry.descriptor.size for entry in self.entries) <= self.window.byte_limit,
            "Artifact page exceeds its byte budget",
        )


@dataclass(frozen=True)
class ArtifactDeferred:
    run_id: str
    window: ArtifactRange
    head: int
    first: ArtifactEntry

    def validate(self) -> None:
        self.window.validate()
        require(
            type(self.head) is int
            and self.window.start < self.window.until <= self.head <= _SQLITE_INTEGER_MAX
            and self.first.descriptor.size > self.window.byte_limit,
            "Invalid deferred artifact range",
        )
        validate_entries((self.first,), self.run_id, start=self.window.start)


@dataclass(frozen=True)
class ArtifactDocument:
    kind: str
    key: str
    payload: str


def validate_entries(entries: tuple[ArtifactEntry, ...], run_id: str, *, start: int = 0) -> None:
    paths: set[str] = set()
    for ordinal, entry in enumerate(entries, start=start):
        require(
            type(entry.ordinal) is int and entry.ordinal == ordinal,
            "Artifact page skipped or reordered an ordinal",
        )
        descriptor = entry.descriptor
        descriptor.validate(run_id)
        require(descriptor.path not in paths, "Artifact page repeats a path")
        paths.add(descriptor.path)
