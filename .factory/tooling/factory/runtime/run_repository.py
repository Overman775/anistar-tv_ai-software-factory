"""Storage operations needed by a workflow journal for one checkout."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.history.artifact_ref import Artifact

if TYPE_CHECKING:
    from factory.runtime.history.artifact_ref import ArtifactDeferred, ArtifactPage, ArtifactRange
    from factory.runtime.knowledge.teacher_models import TeacherJob


@dataclass(frozen=True)
class ArchiveReference:
    """Durable Teacher source and the corresponding public command result."""

    source: str
    location: str


@dataclass(frozen=True)
class ObservationSlice:
    """An active fact range and the committed artifact boundary from one source cut."""

    identity: tuple[int, int]
    head: int
    artifact_head: int
    seal: str | None
    events: tuple[LedgerEvent, ...]


class RunRepository(Protocol):
    """Persist one checkout's run. The coordinator holds the lock across archive preparation and commit."""

    def publish_input(self, root: Path, kind: str, value: object) -> str: ...
    def read_input(self, root: Path, kind: str, key: str) -> object: ...
    def has_current(self, root: Path) -> bool: ...
    def worker_pool_available(
        self, root: Path, pool: str, profile_limit: int, dispatch: str
    ) -> bool: ...
    def get_current(self, root: Path) -> State: ...
    def create_run(self, root: Path, state: State, evidence: Iterable[Artifact]) -> None: ...
    def save_progress(self, root: Path, state: State, evidence: Iterable[Artifact]) -> None: ...
    def store_artifact(
        self, root: Path, run: str, artifact: Artifact, *, attachments: Iterable[Artifact] = ()
    ) -> None: ...
    def artifact_head(self, root: Path, run: str) -> int:
        """Read the committed ordinal boundary of the already authorized Runtime run."""
        ...

    def observation_slice(
        self, root: Path, run: str, start: int, limit: int
    ) -> ObservationSlice | None:
        """Read an indexed live slice. A sealed run still needs normal seal verification."""
        ...

    def collect_artifacts(
        self, root: Path, run: str, window: ArtifactRange
    ) -> AbstractContextManager[tuple[ArtifactPage | ArtifactDeferred, Iterator[bytes]]]:
        """Verify one bounded live page, then yield it with its detached body chunks."""
        ...

    def cleanup_paths(self, root: Path, state: State) -> list[Path]: ...
    def release_current(self, root: Path, run: str) -> None: ...

    def reference(
        self, root: Path, run_id: str, *, stored_source: str | None = None
    ) -> ArchiveReference:
        """Locate a new archive, or resolve its recorded source on an identical retry."""
        ...

    def commit_archive(
        self,
        root: Path,
        state: State,
        usage: dict[str, object],
        pending: dict[str, tuple[str, str, str]],
        review: TeacherJob | None,
    ) -> None:
        """Seal the current active run, evidence and optional Teacher event atomically."""
        ...
