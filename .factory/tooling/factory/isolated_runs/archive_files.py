"""Read archive files into a verifier-owned directory before parsing them."""

import os
import shutil
import stat
from contextlib import ExitStack
from hashlib import file_digest
from math import isfinite
from pathlib import Path
from types import TracebackType
from typing import Annotated, Literal, Self

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from factory.isolated_runs.contracts import (
    SHA256,
    Commit,
    NodeStatus,
    Record,
    Result,
    Run,
    RunID,
    WaitSpan,
)
from factory.review.protocol.shapes import ReviewReportRef
from factory.runtime.contracts import Nonblank
from factory.runtime.workflow_core import graph_identity, require


class ArchiveFiles:
    def __init__(self, directory: Path):
        self.directory = directory.absolute()
        self.identity: os.stat_result | None = None
        self.fd: int | None = None
        self.resources = ExitStack()

    def __enter__(self) -> Self:
        require(
            not self.directory.is_symlink() and not self.directory.is_junction(),
            "Unsafe archive directory",
        )
        info = self.directory.lstat()
        require(stat.S_ISDIR(info.st_mode), "Archive must be a directory")
        self.identity = info
        if os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY"):
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                require(os.path.samestat(info, os.fstat(fd)), "Archive directory changed")
            except BaseException:
                os.close(fd)
                raise
            self.resources.callback(os.close, fd)
            self.fd = fd
        return self

    def __exit__(
        self,
        typ: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.resources.close()

    def _path(self, name: str) -> str | Path:
        require(
            name and name not in {".", ".."} and "/" not in name and "\\" not in name,
            "Unsafe archive entry",
        )
        if self.fd is not None:
            return name
        assert self.identity is not None
        require(
            os.path.samestat(self.identity, self.directory.lstat()), "Archive directory changed"
        )
        return self.directory / name

    def names(self) -> set[str]:
        self._path("manifest.json")
        return set(os.listdir(self.fd if self.fd is not None else self.directory))

    def stat(self, name: str) -> os.stat_result:
        return os.stat(self._path(name), dir_fd=self.fd, follow_symlinks=False)

    def exists(self, name: str) -> bool:
        try:
            self.stat(name)
            return True
        except FileNotFoundError:
            return False

    def copy(self, name: str, target: Path) -> None:
        info = self.stat(name)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe archive file: {name}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        fd = os.open(self._path(name), flags, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as source:
            opened = os.fstat(fd)
            require(
                stat.S_ISREG(opened.st_mode)
                and opened.st_nlink == 1
                and os.path.samestat(info, opened),
                f"Archive file changed: {name}",
            )
            with target.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            latest = os.fstat(fd)
            require(
                latest.st_nlink == 1
                and opened.st_mtime_ns == latest.st_mtime_ns
                and opened.st_ctime_ns == latest.st_ctime_ns
                and opened.st_size == latest.st_size,
                f"Archive file changed: {name}",
            )


class CheckEvidence(Record):
    check_id: Nonblank
    dispatch_id: Nonblank
    criterion_sha256: SHA256
    source_sha256: SHA256
    command_sha256: SHA256 | None
    outcome: Literal["PASS", "FAIL", "BLOCKED", "RUNNING"]
    evidence: Nonblank
    evidence_sha256: SHA256 | None
    origin: Literal["independent", "agent", "unknown"]
    execution_id: Nonblank | None = None
    receipt_sha256: SHA256 | None = None

    @model_validator(mode="after")
    def check_provenance(self) -> Self:
        if self.origin == "agent":
            require(
                self.command_sha256 is None
                and self.execution_id is None
                and self.outcome != "RUNNING"
                and self.evidence_sha256 is not None,
                "Invalid agent check provenance",
            )
        else:
            require(
                self.command_sha256 is not None
                and self.execution_id is not None
                and (
                    self.outcome in {"BLOCKED", "RUNNING"}
                    if self.origin == "unknown"
                    else self.outcome == "BLOCKED"
                    or (self.outcome in {"PASS", "FAIL"} and self.evidence_sha256 is not None)
                ),
                "Invalid command check provenance",
            )
        return self


class PrivateStart(Record):
    original_head: Commit
    original_branch: str | None
    start_commit: Commit
    start_tree: Commit
    preview_sha256: SHA256


def _private_start(run: Run) -> PrivateStart | None:
    if (captured := run.private_input) is None:
        return None
    return PrivateStart(
        original_head=captured.preview.head,
        original_branch=captured.preview.branch,
        start_commit=captured.commit,
        start_tree=captured.tree,
        preview_sha256=captured.preview.sha256,
    )


class ReceiptOwner(Record):
    controller_id: Nonblank
    project_id: Nonblank
    run_id: RunID


class ReceiptInput(Record):
    request_key_digest: SHA256
    definition_sha256: SHA256
    accepted_input_identity: SHA256


class JournalEvidence(Record):
    kind: Literal["journal"] = "journal"
    seal: SHA256
    inventory_digest: SHA256
    packet_digest: SHA256
    lessons_digest: SHA256
    teacher_seed_id: SHA256 | None = None


class BeforeStartProof(Record):
    authority_id: SHA256
    preparation: tuple[SHA256, ...] = ()


class BeforeStartEvidence(Record):
    kind: Literal["before_start"] = "before_start"
    proof: BeforeStartProof


class LostProof(Record):
    reason: Nonblank
    fact_position: NonNegativeInt
    artifact_position: NonNegativeInt
    private_inventory_digest: SHA256


class LastConfirmedStatus(Record):
    revision: PositiveInt
    status: Literal["active", "completed", "cancelled"]
    nodes: dict[Nonblank, NodeStatus]


class LostEvidence(Record):
    kind: Literal["lost"] = "lost"
    last_confirmed_status: LastConfirmedStatus | None
    proof: LostProof


type ReceiptEvidence = Annotated[
    JournalEvidence | BeforeStartEvidence | LostEvidence, Field(discriminator="kind")
]


class ReceiptGit(Record):
    kind: Literal["accepted", "recovery"]
    base: Commit
    head: Commit
    tree: Commit


class AbsentGit(Record):
    kind: Literal["absent"] = "absent"
    reason: Nonblank


type ReceiptGitEvidence = Annotated[ReceiptGit | AbsentGit, Field(discriminator="kind")]


class ReceiptReview(Record):
    review_id: Nonblank
    cut_id: SHA256
    reports: tuple[ReviewReportRef, ...]

    @model_validator(mode="after")
    def check_order(self) -> Self:
        versions = [ref["version"] for ref in self.reports]
        require(
            all(ref["review_id"] == self.review_id for ref in self.reports)
            and versions == sorted(set(versions)),
            "Invalid receipt Review bindings",
        )
        return self


class ReceiptGap(Record):
    kind: Literal["journal", "git", "review", "command", "artifact", "diagnostic", "events"]
    reason: Nonblank
    reference: Nonblank | None = None


class ReceiptWaits(Record):
    run_intervals: tuple[WaitSpan, ...]
    worker_intervals_by_dispatch: dict[str, tuple[WaitSpan, ...]]

    @model_validator(mode="after")
    def check_intervals(self) -> Self:
        for spans in (self.run_intervals, *self.worker_intervals_by_dispatch.values()):
            require(
                all(
                    isfinite(span.began_at)
                    and (
                        span.ended_at is None
                        or isfinite(span.ended_at)
                        and span.began_at <= span.ended_at
                    )
                    for span in spans
                ),
                "Invalid receipt wait interval",
            )
        return self


class ResultReceipt(Record):
    """Logical, immutable closure; disk locations and Control effects belong elsewhere."""

    format: Literal[1] = 1
    owner: ReceiptOwner
    input: ReceiptInput
    result: Result
    evidence: ReceiptEvidence
    checks: tuple[CheckEvidence, ...] = ()
    reviews: tuple[ReceiptReview, ...] = ()
    git: ReceiptGitEvidence
    private_start: PrivateStart | None = None
    waits: ReceiptWaits
    diagnostic_id: SHA256 | None = None
    missing: tuple[ReceiptGap, ...] = ()

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if self.result.outcome == "completed":
            require(
                isinstance(self.evidence, JournalEvidence)
                and isinstance(self.git, ReceiptGit)
                and self.git.kind == "accepted"
                and self.git.head == self.result.accepted_sha,
                "Completed receipt lacks accepted Git or journal",
            )
        else:
            require(
                self.result.accepted_sha is None
                and (not isinstance(self.git, ReceiptGit) or self.git.kind == "recovery"),
                "Unsuccessful receipt cannot claim an accepted SHA",
            )
        if not isinstance(self.evidence, JournalEvidence):
            require(
                not self.checks and not self.reviews, "Receipt has no complete journal evidence"
            )
        if self.private_start is not None and isinstance(self.git, ReceiptGit):
            require(self.private_start.start_commit == self.git.base, "Receipt Git base differs")
        review_ids = [review.review_id for review in self.reviews]
        require(review_ids == sorted(set(review_ids)), "Invalid receipt Review order")
        ordered_checks = [
            (check.origin == "agent", check.execution_id or check.dispatch_id)
            for check in self.checks
        ]
        require(ordered_checks == sorted(set(ordered_checks)), "Invalid receipt check order")
        require(
            all(
                check.receipt_sha256 is not None and check.outcome != "RUNNING"
                for check in self.checks
            ),
            "Missing or unfinished receipt check provenance",
        )
        return self

    @property
    def result_id(self) -> str:
        return graph_identity(["result-receipt", self.model_dump(mode="json")])


def archive_digest(path: Path) -> str:
    require(path.is_file() and not path.is_symlink(), f"Missing archived file: {path.name}")
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()
