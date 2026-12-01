"""Typed receipts for each physical and reported stage in an audited Review check."""

from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, with_config
from typing_extensions import TypedDict

from factory.project.contracts import Hash, Nonblank
from factory.runtime.commands.verification import Verification

StageStatus = Literal["PASS", "FAIL", "BLOCKED", "NOT_RUN"]
Count = Annotated[int, Field(ge=0)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckSelection(TypedDict):
    mode: Literal["full", "filtered"]
    selected: Count
    completed: Count
    skipped: NotRequired[Count]
    files: NotRequired[list[Nonblank]]
    tests: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportedStage(TypedDict):
    id: Nonblank
    execution_id: Hash
    status: StageStatus
    observation: Verification | None


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckStageResult(TypedDict):
    id: Nonblank
    execution_id: Hash
    status: StageStatus
    launched: bool | None
    command_index: Count | None
    reason: Nonblank | None
    selection: CheckSelection | None
    observations: list[ReportedStage]
    log_hashes: dict[Literal["stdout_path", "stderr_path"], Hash]
    reused_from: NotRequired[Hash]
