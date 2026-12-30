"""Internal Control and Runtime worker admission messages."""

from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.contracts.runs import RunAddress

DispatchID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Nonempty = Annotated[str, Field(min_length=1)]


class WorkerScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    address: RunAddress
    resource_id: Nonempty
    start_attempt_id: DispatchID


class WorkerTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    scope: WorkerScope
    dispatch_id: DispatchID
    pool: Nonempty
    fingerprint: Digest


class WorkerBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    node_id: Nonempty
    handle: Nonempty
    generation: Annotated[int, Field(ge=0)]


class WorkerConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ticket: WorkerTicket
    binding: WorkerBinding


class WorkerEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ticket: WorkerTicket
    status: Literal["active", "unknown", "effects_stopped", "not_created"]
    binding: WorkerBinding | None = None
    operation_key: Digest | None = None
    proof_id: Nonempty | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.status in {"effects_stopped", "not_created"}:
            if self.operation_key is None or self.proof_id is None:
                raise ValueError(
                    "Terminal worker observation requires operation and proof identities"
                )
            if self.status == "not_created" and self.binding is not None:
                raise ValueError("An uncreated worker cannot have a session binding")
        elif self.operation_key is not None or self.proof_id is not None:
            raise ValueError("Live or unknown worker observation cannot assert cessation")
        return self


class WorkerAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ticket: WorkerTicket
    binding: WorkerBinding | None = None
    evidence: WorkerEvidence | None = None


class Admission(Protocol):
    def request_worker_slot(self, ticket: WorkerTicket, limit: int) -> bool: ...
    def confirm_worker_binding(self, ticket: WorkerTicket, binding: WorkerBinding) -> None: ...
    def reconcile_worker(self, observation: WorkerEvidence) -> WorkerEvidence: ...
    def release_worker_slot(self, observation: WorkerEvidence) -> None: ...
