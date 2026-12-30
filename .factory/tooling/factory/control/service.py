"""Apply owner operations to the queue and observation store on the control host."""

from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from sqlite3 import Error as DatabaseError
from typing import Literal, Protocol

from factory.contracts.runs import (
    AnswerResult,
    AppliedResult,
    ApplyCommand,
    CallContext,
    CheckoutSubmitContext,
    CombinedCheckResult,
    OwnerAnswerReceipt,
    OwnerAnswerResult,
    PublicRunEvent,
    ResultPreview,
    RunAddress,
    RunArtifact,
    RunEventFact,
    RunMaintenance,
    RunReport,
    RunSnapshot,
    RunSubmission,
    RunSummary,
    RunUsage,
    RunWaitUsage,
    WorkerAnswerResult,
)
from factory.control.observations import ObservationRepository, Observations
from factory.control.questions import AnswerRepository
from factory.isolated_runs import history
from factory.isolated_runs.archive_files import ResultReceipt
from factory.isolated_runs.contracts import TIMEOUT_REASON, Answer, AnswerExpired, Request, Run
from factory.isolated_runs.hosts import HostTarget
from factory.isolated_runs.result_export import export_result
from factory.isolated_runs.scheduler import ServerState
from factory.runtime.observability.epic_usage import calculate
from factory.runtime.observability.export_feed import ObservationReader
from factory.runtime.observability.projection import usage_view
from factory.runtime.workflow_core import Invalid, digest, require


def read_run_usage(
    root: Path,
    run: str,
    project: str,
    *,
    reader: ObservationReader,
) -> RunUsage:
    """Project the authorized local scope without an exporter or a live worker."""
    try:
        evidence = reader.read_epic(root, run, expected_project=project)
        require(evidence.root == run and evidence.project == project, "Access denied")
        epic = calculate(evidence)
        waits = {
            run_id: RunWaitUsage.model_validate(wait._asdict())
            for run_id, wait in evidence.waits.items()
        }
    except FileNotFoundError, LookupError:
        raise Invalid("No locally observed run in the selected project") from None
    except ValueError, OSError, DatabaseError:
        raise Invalid("Could not verify local usage evidence") from None
    return usage_view(epic, project, waits, [])


class ControlRepository(ObservationRepository, AnswerRepository, Protocol):
    def list(self) -> list[Run]: ...
    def server_state(self, target: HostTarget) -> ServerState: ...
    def stop(self, run_id: str, reason: str) -> Run: ...


def _summary(address: RunAddress, record: dict[str, object]) -> RunSummary:
    return RunSummary.model_validate(
        {
            **record,
            "address": address,
            "project_id": record.get("profile_id"),
            "intake": "accepted" if record.get("result_id") else "pending",
        }
    )


def _receipt_fields(receipt: ResultReceipt) -> dict[str, object]:
    coverage: str = receipt.evidence.kind
    if coverage == "journal":
        coverage = "journal_only" if receipt.git.kind == "absent" else "complete"
    return {
        "run_id": receipt.owner.run_id,
        "result_id": receipt.result_id,
        "outcome": receipt.result.outcome,
        "coverage": coverage,
        "missing": [gap.model_dump(mode="json") for gap in receipt.missing],
        "git": receipt.git.model_dump(mode="json"),
    }


def verified_result(
    receipt: ResultReceipt, registry_match: Literal["matched", "not_checked"]
) -> dict[str, object]:
    return {
        **_receipt_fields(receipt),
        "integrity": "valid",
        "registry_match": registry_match,
        "result": receipt.result.model_dump(mode="json"),
        "checks": [check.model_dump(mode="json") for check in receipt.checks],
    }


class Control:
    def __init__(
        self,
        repository: ControlRepository,
        *,
        submit_request: Callable[[str, Request], Run],
        answer_owner: Callable[[str, Answer], Run],
        find_owner_answer: Callable[[Run, str], Answer | None],
        wake: Callable[[], None],
        checkout: Path | None = None,
        read_profile: str | None = None,
        wake_after_submit: bool = True,
        result_preview: Callable[[str], ResultPreview] | None = None,
        apply_result: Callable[[str, ApplyCommand], AppliedResult] | None = None,
        verify_result: Callable[[str, str], CombinedCheckResult] | None = None,
    ):
        self.repository = repository
        self.observations = Observations(repository)
        self.submit_request = submit_request
        self.answer_owner = answer_owner
        self.find_owner_answer = find_owner_answer
        self.wake = wake
        self.checkout = checkout
        self.read_profile = read_profile
        self.wake_after_submit = wake_after_submit
        self.result_preview = result_preview
        self.apply_result = apply_result
        self.verify_result = verify_result

    def _authorize_factory(self, context: CallContext, factory_id: str, action: str) -> None:
        require(action in context.actions and context.factory_id == factory_id, "Access denied")
        require(self.repository.project_id() == factory_id, "Access denied")

    def submit(
        self,
        context: CallContext | CheckoutSubmitContext,
        factory_id: str | None,
        config: str,
        request: Request,
    ) -> RunSubmission:
        if isinstance(context, CheckoutSubmitContext):
            require(
                self.checkout is not None
                and context.checkout == self.checkout
                and factory_id is None,
                "Access denied",
            )
        else:
            require(factory_id is not None, "Factory identity is unavailable")
            assert factory_id is not None
            self._authorize_factory(context, factory_id, "submit")
        run = self.submit_request(config, request)
        if factory_id is None:
            # The first accepted submission persists the identity in its own transaction.
            factory_id = self.repository.project_id()
            require(factory_id is not None, "Factory identity is unavailable")
            assert factory_id is not None
        if self.wake_after_submit:
            self.wake()
        address = RunAddress(factory_id=factory_id, run_id=run.id)
        return RunSubmission(address=address, summary=_summary(address, run.public()))

    def list(
        self, context: CallContext, factory_id: str, limit: int | None = None
    ) -> list[RunSummary]:
        self._authorize_factory(context, factory_id, "read")
        require(limit is None or (type(limit) is int and limit > 0), "Limit must be positive")
        runs = self.repository.list()
        rows = []
        for run in runs[:limit]:
            address = RunAddress(factory_id=factory_id, run_id=run.id)
            public = _summary(address, run.public())
            if run.target is not None:
                server = run.target.server
                maintenance = RunMaintenance(
                    draining=self.repository.server_state(run.target).draining,
                    reserved_runs=sum(
                        other.reserved
                        and other.target is not None
                        and other.target.server == server
                        for other in runs
                    ),
                )
                public = public.model_copy(update={"maintenance": maintenance})
            rows.append(public)
        return rows

    def get(self, context: CallContext, address: RunAddress) -> RunSummary:
        return _summary(address, self.observations.get(context, address))

    def _read_binding(self, context: CallContext, address: RunAddress) -> tuple[Path, Run, str]:
        self._authorize_factory(context, address.factory_id, "read")
        require(self.checkout is not None, "Project evidence requires the local Control host")
        assert self.checkout is not None
        run = self.repository.get(address.run_id)
        project = run.profile_id
        require(
            project is not None and (self.read_profile is None or self.read_profile == project),
            "Run is outside the selected project profile",
        )
        assert project is not None
        return self.checkout, run, project

    def artifacts(self, context: CallContext, address: RunAddress) -> Sequence[RunArtifact]:
        root, run, project = self._read_binding(context, address)
        return history.list_artifacts(root, run.id, project, address.factory_id)

    def report(
        self, context: CallContext, address: RunAddress, node: str, dispatch: str
    ) -> RunReport:
        root, run, project = self._read_binding(context, address)
        return history.read_report(root, run.id, project, address.factory_id, node, dispatch)

    def export_artifact(
        self, context: CallContext, address: RunAddress, path: str, output: Path
    ) -> RunArtifact:
        root, run, project = self._read_binding(context, address)
        try:
            return history.export_artifact(root, run.id, project, address.factory_id, path, output)
        except FileExistsError:
            raise Invalid("Artifact destination already exists") from None

    def verify(self, context: CallContext, address: RunAddress) -> dict[str, object]:
        root, run, project = self._read_binding(context, address)
        receipt = history.ready_result(root, run.id, result_id=run.result_id)
        require(
            receipt is not None, "Run has no accepted result. Read runs status for intake progress."
        )
        assert receipt is not None
        require(
            (receipt.owner.controller_id, receipt.owner.project_id, receipt.owner.run_id)
            == (address.factory_id, project, run.id),
            "Accepted result belongs to another project or run",
        )
        return verified_result(receipt, "matched")

    def export(self, context: CallContext, address: RunAddress, output: Path) -> dict[str, object]:
        root, run, _ = self._read_binding(context, address)
        manifest = export_result(root, run.id, output)
        return {
            **_receipt_fields(manifest.receipt),
            "output": str(output),
            "members": [member.model_dump(mode="json") for member in manifest.members],
        }

    def logs(self, context: CallContext, address: RunAddress) -> dict[str, object]:
        root, run, _ = self._read_binding(context, address)
        return history.read_log(root, run, address.factory_id)

    def watch(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> Generator[PublicRunEvent]:
        for event in self.observations.watch(context, address, after):
            data = (
                RunSnapshot.model_validate(event.data)
                if event.kind == "checkpoint"
                else RunEventFact.model_validate(event.data)
            )
            yield PublicRunEvent(
                address=event.address,
                source_id=event.source_id,
                cursor=event.cursor,
                kind=event.kind,
                data=data,
            )

    def answer(
        self,
        context: CallContext,
        address: RunAddress,
        question_id: str,
        text: str,
        authorize_failure: bool = False,
    ) -> AnswerResult:
        self.observations.authorize(context, address, "answer")
        require(text.strip(), "Owner answer must not be blank")
        reply = Answer(question=question_id, text=text, authorize_failure=authorize_failure)
        current = self.repository.get(address.run_id)
        owner_question = current.question is not None and current.question.id == question_id
        owner_replay = self.find_owner_answer(current, question_id) is not None
        expiry = current.question_expiry(question_id)
        owner_expired = expiry is not None and expiry.kind == "owner"
        managed = current.pilot_bundle_sha256 is not None or current.intake is not None
        if managed and not (owner_question or owner_replay or owner_expired):
            command = self.repository.record_answer(
                address.run_id, reply.question, reply.text, reply.authorize_failure
            )
            if command.state in {"recorded", "unknown"} or command.reason == TIMEOUT_REASON:
                self.wake()
            return WorkerAnswerResult.model_validate(command.model_dump(exclude={"answer"}))

        try:
            run = self.answer_owner(address.run_id, reply)
        except AnswerExpired:
            self.wake()
            raise
        pending = (
            run.answer is not None
            and run.answer.question == question_id
            and (
                (run.question is not None and run.question.id == question_id)
                or run.journal_status is None
                or run.journal_status.answers.get(question_id) != run.answer.text
            )
        )
        if not owner_replay or pending:
            self.wake()
        receipt = None
        if managed:
            ledger_recorded = (
                run.journal_status is not None
                and run.journal_status.answers.get(question_id) == reply.text
            )
            command_key = address.model_dump_json() + ":" + question_id
            receipt = OwnerAnswerReceipt(
                command_id="owner-answer-" + digest(command_key.encode()),
                question_id=question_id,
                state="ledger_recorded"
                if ledger_recorded
                else "recorded"
                if pending
                else "unknown",
            )
        return OwnerAnswerResult(summary=_summary(address, run.public()), receipt=receipt)

    def stop(self, context: CallContext, address: RunAddress, reason: str) -> RunSummary:
        self.observations.authorize(context, address, "stop")
        require(reason.strip(), "Stop reason must not be blank")
        run = self.repository.stop(address.run_id, reason)
        self.wake()
        return _summary(address, run.public())

    def result(self, context: CallContext, address: RunAddress) -> ResultPreview:
        self.observations.authorize(context, address, "read")
        require(self.result_preview is not None, "Result preview requires the local Control host")
        assert self.result_preview is not None
        return self.result_preview(address.run_id)

    def apply(
        self, context: CallContext, address: RunAddress, command: ApplyCommand
    ) -> AppliedResult:
        self.observations.authorize(context, address, "apply")
        require(self.apply_result is not None, "Apply requires the local Control host")
        assert self.apply_result is not None
        return self.apply_result(address.run_id, command)

    def check_result(
        self, context: CallContext, address: RunAddress, check_id: str
    ) -> CombinedCheckResult:
        self.observations.authorize(context, address, "check-result")
        require(
            self.verify_result is not None, "Combined verification needs the Local Control host"
        )
        assert self.verify_result is not None
        return self.verify_result(address.run_id, check_id)
