"""Apply worker admission and reconciliation through trusted receiver observations."""

from collections.abc import Callable

from factory.contracts.admission import Admission, WorkerEvidence, WorkerTicket
from factory.runtime.workflow_core import require


def grant_worker(
    admission: Admission,
    ticket: WorkerTicket,
    limit: int,
    *,
    deliver: Callable[[WorkerTicket], WorkerTicket],
    checkpoint: Callable[[], None],
) -> None:
    if admission.request_worker_slot(ticket, limit):
        checkpoint()
        receipt = deliver(ticket)
        checkpoint()
        require(receipt == ticket, "Receiver acknowledged another worker ticket")


def observe_worker(admission: Admission, observation: WorkerEvidence) -> None:
    if observation.binding is not None:
        admission.confirm_worker_binding(observation.ticket, observation.binding)
    reconciled = admission.reconcile_worker(observation)
    if reconciled.status in {"effects_stopped", "not_created"}:
        admission.release_worker_slot(reconciled)
