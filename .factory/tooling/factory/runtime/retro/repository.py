"""Persistence contract for findings and their observations across runs."""

from pathlib import Path
from typing import Protocol

from factory.runtime.retro.models import (
    Attempt,
    AttemptUpdate,
    Decision,
    Finding,
    FindingDecision,
    FindingHistory,
    FindingMatch,
    FindingStatus,
    ObservationReceipt,
    RetroAssignment,
    RetroReceipt,
    RetroReport,
)


class RetroRepository(Protocol):
    def register_assignment(self, root: Path, assignment: RetroAssignment) -> None: ...
    def revoke_assignment(self, root: Path, dispatch: str) -> None: ...
    def submit(
        self, root: Path, dispatch: str, report: RetroReport, *, variant: str
    ) -> RetroReceipt: ...
    def import_report(
        self, root: Path, assignment: RetroAssignment, report: RetroReport
    ) -> RetroReceipt: ...
    def receipt(self, root: Path, variant: str, dispatch: str) -> RetroReceipt | None: ...
    def closed_pr_attempts(self, root: Path, variant: str) -> tuple[Attempt, ...]: ...
    def list_findings(
        self,
        root: Path,
        variant: str,
        *,
        process: str | None = None,
        status: FindingStatus | None = None,
        decision: Decision | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Finding, ...]: ...
    def search(
        self, root: Path, variant: str, query: str, *, process: str | None = None, limit: int = 3
    ) -> tuple[FindingMatch, ...]: ...
    def show(self, root: Path, variant: str, finding_id: str) -> FindingHistory | None: ...
    def find_episode(
        self, root: Path, variant: str, source_id: str, episode: str
    ) -> ObservationReceipt | None: ...
    def rebuild_index(self, root: Path, variant: str) -> int: ...
    def reserve_attempt(
        self, root: Path, variant: str, finding_id: str, run_id: str
    ) -> Attempt: ...
    def update_attempt(
        self, root: Path, variant: str, finding_id: str, attempt_id: str, update: AttemptUpdate
    ) -> Attempt: ...
    def record_decision(
        self, root: Path, variant: str, finding_id: str, revision: int, decision: FindingDecision
    ) -> Finding: ...
    def record_decisions(
        self, root: Path, variant: str, choices: list[tuple[str, int, FindingDecision]]
    ) -> list[Finding]: ...
