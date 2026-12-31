"""Validate the returned Done Signal against the exact staged task files."""

from pathlib import Path
from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, StringConstraints, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory import file_reader
from factory.decompose.contracts import LoadResult, Text
from factory.decompose.graph.task_data import load_tasks
from factory.decompose.staging.files import staged_files
from factory.project.profile_io import sha

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ManifestFile(TypedDict):
    path: Text
    sha256: Sha256
    content_base64: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class DoneSignal(TypedDict):
    status: Literal["DONE"]
    staging_root: Text
    task_count: Annotated[int, Field(gt=0)]
    blockers: Annotated[list[Text], Field(max_length=0)]
    files: Annotated[list[ManifestFile], Field(min_length=1)]


DONE_SIGNAL = TypeAdapter[DoneSignal](DoneSignal)


def staged_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha(file_reader.read_bytes(path))
        for path in staged_files(root)
    }


def inspect_delivery(root: Path) -> tuple[dict[str, str], LoadResult]:
    """The manifest and the published tasks must describe the very same file set."""
    hashes = staged_hashes(root)
    loaded = load_tasks(root)
    cards = [Path(path) for task in loaded["tasks"].values() if (path := task["markdown_file"])]
    names = [entry["relative_file"] for entry in loaded["envelopes"]]
    names.extend(str(path.relative_to(root)) for path in cards)
    if {Path(name).as_posix() for name in names} != hashes.keys():
        loaded["errors"].append(
            "Staging must contain exactly the task envelopes and referenced Markdown"
        )
    if len({path.name for path in cards}) != len(cards):
        loaded["errors"].append("Duplicate published task filename")
    return hashes, loaded


def staged_manifest(root: Path) -> tuple[dict[str, str], int]:
    hashes, loaded = inspect_delivery(root)
    if loaded["errors"]:
        raise ValueError("; ".join(loaded["errors"]))
    return hashes, len(loaded["tasks"])
