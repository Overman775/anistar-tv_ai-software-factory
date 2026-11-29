"""Records exchanged between Retro, the coordinator and the registry."""

from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

type Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")]
type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
type Revision = Annotated[int, Field(ge=1)]
type Stamp = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{64}|DELETED)$")]
type Mode = Literal["record", "analysis-only"]
type FindingStatus = Literal[
    "unconfirmed", "open", "prepared", "awaiting-check", "verified", "reopened", "closed"
]
type Presence = Literal["present", "absent", "unknown"]
type ObservationEffect = Literal["reopened", "verified", "unknown"]
type Decision = Literal[
    "deferred-limit",
    "waiting-related-pr",
    "awaiting-evidence",
    "skipped",
    "reconsider",
    "selected",
    "lesson",
]
type AttemptStatus = Literal[
    "active",
    "failed",
    "verified",
    "delivered",
    "deployed",
    "confirmed",
    "reopened",
    "closed-unmerged",
    "merged",
]


def _safe_path(path: str) -> str:
    posix = PurePosixPath(path)
    if (
        path in {"", "."}
        or posix.as_posix() != path
        or ".." in posix.parts
        or posix.is_absolute()
        or PureWindowsPath(path).drive
        or "\\" in path
        or "\x00" in path
    ):
        raise ValueError("Expected a canonical repo-relative file path")
    return path


type RepoPath = Annotated[str, AfterValidator(_safe_path)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class VersionEvidence(Record):
    ref: Text
    files: dict[RepoPath, Stamp]


class RetroSource(Record):
    source_id: Identifier
    process: Identifier
    evidence: tuple[Text, ...] = ()
    versions: tuple[VersionEvidence, ...] = ()

    @model_validator(mode="after")
    def version_refs(self) -> Self:
        refs = {version.ref for version in self.versions}
        if len(refs) != len(self.versions) or not refs.issubset(self.evidence):
            raise ValueError("Version evidence must have unique references pinned in this source")
        return self


class RetroAssignment(Record):
    dispatch: Identifier
    variant: Identifier
    mode: Mode
    sources: tuple[RetroSource, ...]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        if len({source.source_id for source in self.sources}) != len(self.sources):
            raise ValueError("Source IDs in an assignment must be unique")
        return self

    def validate_report(
        self, report: RetroReport, *, imported: bool = False
    ) -> tuple[VersionEvidence | None, ...]:
        if report.variant != self.variant:
            raise RetroError("retro_assignment", "Report variant is outside the assignment")
        if not imported and (report.dispatch != self.dispatch or report.mode != self.mode):
            raise RetroError(
                "retro_assignment", "Report dispatch and mode must match the assignment"
            )
        sources = {source.source_id: source for source in self.sources}
        result: list[VersionEvidence | None] = []
        for observation in report.observations:
            source = sources.get(observation.source_id)
            if (
                source is None
                or source.process != observation.process
                or observation.evidence not in source.evidence
            ):
                raise RetroError(
                    "retro_scope", "Episode evidence is outside the assignment sources"
                )
            versions = {version.ref: version for version in source.versions}
            ref = observation.version_evidence
            if ref is not None and ref not in versions:
                raise RetroError("retro_scope", "Version evidence is outside the assigned source")
            result.append(versions[ref] if ref is not None else None)
        return tuple(result)


class RetroObservation(Record):
    source_id: Identifier
    episode: Text
    evidence: Text
    version_evidence: Text | None = None
    process: Identifier
    operation: Text
    condition: Text
    symptom: Text
    rationale: Text
    outcome: Literal["failure", "success", "skipped", "unknown"]
    comparable: bool = False
    finding_id: Identifier | None = None
    new_group: Identifier | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Report-local key for distinct episodes of the same newly identified problem",
    )
    expected_revision: Revision | None = None
    candidate_ids: tuple[Identifier, ...] = ()
    excess_work: Text | None = None

    @model_validator(mode="after")
    def finding_revision(self) -> Self:
        if (self.finding_id is None) != (self.expected_revision is None):
            raise ValueError("A finding link requires its current revision")
        if self.new_group is not None and (self.finding_id is not None or self.candidate_ids):
            raise ValueError("A new group cannot reference existing or unresolved findings")
        if self.finding_id is not None and self.candidate_ids:
            raise ValueError("A finding link and unresolved candidates are mutually exclusive")
        if len(set(self.candidate_ids)) != len(self.candidate_ids):
            raise ValueError("Candidate IDs must be unique")
        return self


class RetroReport(Record):
    dispatch: Identifier
    variant: Identifier
    mode: Mode
    summary: Text
    observations: tuple[RetroObservation, ...] = ()

    @model_validator(mode="after")
    def unique_episodes(self) -> Self:
        keys = {(observation.source_id, observation.episode) for observation in self.observations}
        if len(keys) != len(self.observations):
            raise ValueError("Episodes within a report must be unique")
        return self


class ObservationReceipt(Record):
    source_id: Identifier
    episode: Text
    finding_id: Identifier
    observation_id: Identifier
    revision: Revision


class RetroReceipt(Record):
    dispatch: Identifier
    variant: Identifier
    observations: tuple[ObservationReceipt, ...]


class Finding(Record):
    finding_id: Identifier
    variant: Identifier
    process: Identifier
    operation: Text
    condition: Text
    symptom: Text
    status: FindingStatus
    revision: Revision
    last_observed: str
    decision: Decision | None = None


class FileVersion(Record):
    before: Stamp
    after: Stamp


class AttemptUpdate(Record):
    request_id: Identifier
    status: Literal[
        "failed", "verified", "delivered", "deployed", "pr-open", "closed-unmerged", "merged"
    ]
    evidence: Text
    files: dict[RepoPath, FileVersion] = Field(default_factory=dict)
    reference: Text | None = None

    @model_validator(mode="after")
    def checked_files(self) -> Self:
        if self.status == "verified":
            if not self.files or any(file.before == file.after for file in self.files.values()):
                raise ValueError(
                    "A verified attempt needs before and after stamps for every changed file"
                )
        elif self.files:
            raise ValueError("File stamps belong to the verified attempt")
        return self


class Attempt(Record):
    attempt_id: Identifier
    finding_id: Identifier
    run_id: Identifier
    status: AttemptStatus
    started_at: str
    updates: tuple[AttemptUpdate, ...] = ()

    @property
    def checked_files(self) -> dict[RepoPath, FileVersion]:
        for update in self.updates:
            if update.status == "verified":
                return update.files
        return {}

    def pr_update(self, reference: str) -> AttemptUpdate | None:
        return next(
            (
                update
                for update in reversed(self.updates)
                if update.reference == reference
                and update.status in {"pr-open", "closed-unmerged", "merged"}
            ),
            None,
        )

    @property
    def last_pr_event(self) -> AttemptUpdate | None:
        return next(
            (
                u
                for u in reversed(self.updates)
                if u.status in {"pr-open", "closed-unmerged", "merged"}
            ),
            None,
        )

    def with_update(self, update: AttemptUpdate) -> Self:
        if update.status in {"pr-open", "closed-unmerged", "merged"}:
            ref = update.reference
            if not ref or not any(
                u.status == "delivered" and u.reference == ref for u in self.updates
            ):
                raise RetroError(
                    "retro_transition", "PR state needs its recorded delivery reference"
                )
            previous = self.pr_update(ref)
            last = previous.status if previous is not None else "pr-open"
            transitions = {
                "pr-open": {"closed-unmerged", "merged"},
                "closed-unmerged": {"pr-open", "merged"},
            }
            if update.status not in transitions.get(last, set()):
                raise RetroError("retro_transition", "Invalid transition for this PR")
            status: AttemptStatus = self.status
            if status not in {"deployed", "confirmed", "reopened"}:
                status = "delivered" if update.status == "pr-open" else update.status
            return self.model_copy(update={"status": status, "updates": (*self.updates, update)})
        if update.status == "delivered" and self.status in {"deployed", "confirmed", "reopened"}:
            if any(u.status == "delivered" for u in self.updates):
                raise RetroError("retro_transition", "A handoff was already recorded")
            return self.model_copy(update={"updates": (*self.updates, update)})
        allowed = {
            "active": {"failed", "verified"},
            "verified": {"delivered", "deployed"},
            "delivered": {"deployed"},
            "closed-unmerged": {"deployed"},
            "merged": {"deployed"},
        }
        if update.status not in allowed.get(self.status, set()):
            raise RetroError("retro_transition", "Attempt update is invalid in its current state")
        if update.status == "deployed":
            delivery_refs = {
                ref
                for item in self.updates
                if item.status == "delivered"
                for ref in (item.evidence, item.reference)
            }
            if update.evidence == update.reference or update.evidence in delivery_refs:
                raise RetroError(
                    "retro_transition", "Deployment needs evidence distinct from delivery"
                )
        return self.model_copy(update={"status": update.status, "updates": (*self.updates, update)})

    def presence(self, evidence: VersionEvidence | None) -> Presence:
        if evidence is None or not (files := self.checked_files):
            return "unknown"
        observed = {path: evidence.files.get(path) for path in files}
        if all(observed[path] == versions.after for path, versions in files.items()):
            return "present"
        if all(observed[path] == versions.before for path, versions in files.items()):
            return "absent"
        return "unknown"

    def observe(
        self,
        observation: RetroObservation,
        evidence: VersionEvidence | None,
        observation_id: str,
        *,
        same_operation: bool,
    ) -> tuple[Self, Presence, ObservationEffect]:
        presence = self.presence(evidence)
        if presence != "present" or evidence is None:
            return self, presence, "unknown"
        attempt = self
        if self.status in {"verified", "delivered", "closed-unmerged", "merged"}:
            # The archived source itself proves use of the checked change.
            attempt = self.with_update(
                AttemptUpdate(request_id=observation_id, status="deployed", evidence=evidence.ref)
            )
        if attempt.status not in {"deployed", "confirmed"} or not (
            observation.comparable and same_operation
        ):
            return attempt, presence, "unknown"
        if observation.outcome == "failure":
            return attempt.model_copy(update={"status": "reopened"}), presence, "reopened"
        if observation.outcome == "success":
            return attempt.model_copy(update={"status": "confirmed"}), presence, "verified"
        return attempt, presence, "unknown"


class Observation(Record):
    receipt: ObservationReceipt
    report: RetroObservation
    observed_at: str
    version: VersionEvidence | None
    presence: Presence
    effect: ObservationEffect
    attempt_id: Identifier | None


class FindingDecision(Record):
    request_id: Identifier
    run_id: Identifier
    decision: Decision
    reason: Text
    evidence: Text | None = None
    related_finding_id: Identifier | None = None
    observation_ids: tuple[Identifier, ...] = ()


class FindingHistory(Record):
    finding: Finding
    observations: tuple[Observation, ...]
    attempts: tuple[Attempt, ...]
    decisions: tuple[FindingDecision, ...]


class FindingMatch(Record):
    finding: Finding
    snippet: str


class RetroError(ValueError):
    def __init__(
        self, code: str, message: str, *, finding_id: str | None = None, revision: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.finding_id = finding_id
        self.revision = revision
