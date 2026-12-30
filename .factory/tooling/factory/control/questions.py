"""Owner-authorized answer commands."""

from typing import Protocol

from factory.contracts.runs import AnswerCommand


class AnswerRepository(Protocol):
    def record_answer(
        self, run_id: str, question_id: str, text: str, authorize_failure: bool
    ) -> AnswerCommand: ...
