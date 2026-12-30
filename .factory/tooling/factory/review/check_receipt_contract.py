"""Typed receipts for each physical and reported stage in an audited Review check."""

from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, FiniteFloat, with_config
from typing_extensions import TypedDict

from factory.project.contracts import Hash, Nonblank
from factory.runtime.commands.verification import Verification

StageStatus = Literal["PASS", "FAIL", "BLOCKED", "NOT_RUN"]
RunnerKind = Literal["checker", "unittest", "factory-check"]
Count = Annotated[int, Field(ge=0)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckSelection(TypedDict):
    mode: Literal["full", "filtered"]
    selected: Count
    completed: Count
    skipped: NotRequired[Count]
    files: NotRequired[list[Nonblank]]
    tests: NotRequired[list[Nonblank]]
    skipped_tests: NotRequired[list[Nonblank]]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportedStage(TypedDict):
    id: Nonblank
    execution_id: Hash
    status: StageStatus
    observation: Verification | None


@with_config(ConfigDict(strict=True, extra="forbid"))
class CommandProvenance(TypedDict):
    kind: RunnerKind
    runner_revision: Nonblank
    runtime: Nonblank
    runtime_sha256: Hash
    environment_sha256: Hash
    subject: Nonblank
    subject_sha256: Hash
    delivery_entries_sha256: NotRequired[Hash]
    runner_sha256: Hash
    requirements_sha256: Hash
    dev_requirements_sha256: NotRequired[Hash]
    makefile_sha256: NotRequired[Hash | None]
    devtools_sha256: NotRequired[Hash]
    installed_tests_sha256: NotRequired[Hash]
    integration_tests_sha256: NotRequired[Hash]
    report_path: NotRequired[Nonblank]
    report_sha256: NotRequired[Hash]
    stages: NotRequired[list[Nonblank]]


class PreparedProvenance(TypedDict, total=False):
    kind: RunnerKind
    runner_revision: str
    runtime: str
    runtime_sha256: str
    environment_sha256: str
    subject: str
    subject_sha256: str
    delivery_entries_sha256: str
    runner_sha256: str
    requirements_sha256: str
    dev_requirements_sha256: str
    makefile_sha256: str | None
    devtools_sha256: str
    installed_tests_sha256: str
    integration_tests_sha256: str
    report_path: str
    report_sha256: str
    stages: list[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckTiming(TypedDict):
    start: FiniteFloat
    end: FiniteFloat


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckStageResult(TypedDict):
    id: Nonblank
    execution_id: Hash
    status: StageStatus
    launched: bool | None
    timing: NotRequired[CheckTiming]
    command_index: Count | None
    reason: Nonblank | None
    selection: CheckSelection | None
    observations: list[ReportedStage]
    log_hashes: dict[Literal["stdout_path", "stderr_path"], Hash]
    reused_from: NotRequired[Hash]
    provenance: NotRequired[CommandProvenance]
