"""Serve bounded observation frames from the verified Runtime's read-only cuts."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from factory.database.provider import current_database
from factory.database.sqlite.workflow_db import read_only
from factory.isolated_runs import receiver_read
from factory.isolated_runs.binding import read_binding
from factory.isolated_runs.observation_stream import (
    End,
    EndFrame,
    ObservationError,
    ObservationFrame,
    ObservationRequest,
    PageFrame,
    Pulse,
    PulseFrame,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    _check_receipt,
    _check_view_binding,
    encode_observation_frame,
)

if TYPE_CHECKING:
    from typing import BinaryIO

    from factory.contracts.runs import FactPage, FactSource
    from factory.isolated_runs.binding import Binding, Lease
    from factory.runtime.contracts import State
    from factory.runtime.run_repository import ObservationSlice

_VIEW_INTERVAL = 0.5
_STATE_INTERVAL = 1.0


def _page_allowed(directory: Path, binding: Binding, source: FactSource) -> bool:
    if not binding.opensandbox and (binding.mode != "container" or binding.worker_scope is None):
        return True
    receipt = receiver_read.start_receipt(directory)
    _check_receipt(receipt, source)
    return receipt is not None


def _page_from_cut(
    cut: ObservationSlice, state: State | None, request: ObservationRequest, position: int
) -> FactPage:
    if cut.seal is None:
        return receiver_read.project_fact_slice(
            request.source.address.run_id, position, cut.head, cut.events
        )
    if state is None or len(state["events"]) != cut.head:
        raise ObservationError("source")
    return receiver_read.project_fact_page(state, position, limit=request.page_limit)


def _check_binding(directory: Path, binding: Binding) -> None:
    if read_binding(directory) != binding:
        raise ObservationError("binding")


def _check_cut(
    cut: ObservationSlice | None, identity: tuple[int, int] | None, head: int, artifact_head: int
) -> None:
    if cut is None:
        if identity is not None or head:
            raise ObservationError("source")
        return
    if identity is not None and cut.identity != identity:
        raise ObservationError("binding")
    if cut.head < head or cut.artifact_head < artifact_head:
        raise ObservationError("source")


def serve_observation(
    directory: Path, request: ObservationRequest, stdout: BinaryIO, soft_deadline: float
) -> None:
    """Read one bounded cut at a time. Only the foreground process owns stdout."""
    with read_only():
        binding = read_binding(directory)
        root = Path(binding.workspace)
        if root != Path.cwd().resolve():
            raise ObservationError("binding")
        try:
            receiver_read.validate_fact_source(binding, request.source)
        except ValueError:
            raise ObservationError("binding") from None
        sequence = 0

        def emit(frame: ObservationFrame) -> None:
            nonlocal sequence
            _check_binding(directory, binding)
            data = encode_observation_frame(frame)
            if stdout.write(data) != len(data):
                raise ObservationError("interrupted")
            stdout.flush()
            sequence += 1

        emit(
            ReadyFrame(
                seq=sequence,
                kind="ready",
                payload=Ready(
                    source=request.source,
                    requested_start=request.next_fact,
                    protocol="factory-observation/1",
                ),
            )
        )
        from factory.database.sqlite.isolated_run_history import finite_observation_state

        position = head = request.next_fact
        artifact_head = 0
        identity = None
        seal = None
        state: State | None = None
        state_requests: tuple[Lease, ...] = ()
        next_view = next_state = 0.0
        last_view_at = 0.0
        previous_view: View | None = None
        runs = current_database().runs
        while (now := time.monotonic()) < soft_deadline:
            _check_binding(directory, binding)
            # A scheduled View may find no journal yet. Sample exit before that cut.
            receiver = (
                receiver_read.observation_process(directory, binding) if now >= next_view else None
            )
            cut = runs.observation_slice(root, binding.run_id, position, request.page_limit)
            _check_cut(cut, identity, head, artifact_head)
            if cut is not None:
                first_cut = identity is None
                identity = cut.identity
                head, artifact_head = cut.head, cut.artifact_head
            else:
                first_cut = False
            if receiver is not None or first_cut or (cut is not None and cut.seal != seal):
                if receiver is None:
                    # The new journal or seal also forces a fresh state read below.
                    receiver = receiver_read.observation_process(directory, binding)
                exited = receiver.process == "exited" and (
                    previous_view is None or previous_view.control.process != "exited"
                )
                # Review links commit before their requests. A new request must never
                # be checked against a parent snapshot taken before publication.
                if cut is not None and (
                    now >= next_state
                    or cut.seal != seal
                    or first_cut
                    or exited
                    or receiver.requests != state_requests
                ):
                    state = None
                    # A managed Runtime can seal before Control accepts its history.
                    state = finite_observation_state(
                        root, binding.run_id, terminal=cut.seal is not None
                    )
                    if state is None or len(state["events"]) < head:
                        raise ObservationError("source")
                    seal = cut.seal
                    state_requests = receiver.requests
                    next_state = now + _STATE_INTERVAL
                control = receiver_read.observation_view(
                    directory, binding, state, receiver=receiver
                )
                _check_view_binding(control, request.source)
                view = View(control=control, artifact_head=artifact_head)
                if view != previous_view or now - last_view_at >= _STATE_INTERVAL:
                    emit(ViewFrame(seq=sequence, kind="view", payload=view))
                    previous_view = view
                    last_view_at = now
                elif cut is None or position == head:
                    # This tick has neither a changed view nor a page to send. Waiting
                    # from the previous flush would skip it by the cost of that read.
                    emit(PulseFrame(seq=sequence, kind="pulse", payload=Pulse()))
                next_view = now + _VIEW_INTERVAL
            if cut is not None and position < head:
                if not _page_allowed(directory, binding, request.source):
                    time.sleep(max(0, min(next_view, soft_deadline) - time.monotonic()))
                    continue
                try:
                    page = _page_from_cut(cut, state, request, position)
                except receiver_read.FactProjectionLimit:
                    raise ObservationError("limit") from None
                emit(PageFrame(seq=sequence, kind="page", payload=page))
                position = page.end
                continue
            time.sleep(max(0, min(next_view, soft_deadline) - time.monotonic()))
        if previous_view is None:
            raise ObservationError("interrupted")
        emit(EndFrame(seq=sequence, kind="end", payload=End(reason="lease", sent_until=position)))
