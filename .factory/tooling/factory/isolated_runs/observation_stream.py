"""Internal UTF-8 framing and a finite reader for one bound Runtime."""

from __future__ import annotations

import json
import math
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field, PrivateAttr, TypeAdapter, ValidationError

from factory.contracts.runs import (
    FACT_FRAME_BYTES,
    FACT_PAGE_LIMIT,
    FactPage,
    FactSource,
    ledger_source_id,
)
from factory.isolated_runs.contracts import Record
from factory.isolated_runs.receiver_records import ObservationView

if TYPE_CHECKING:
    from factory.isolated_runs.receiver_records import StartReceipt

OBSERVATION_CHUNK_BYTES = 4 * 1024
OBSERVATION_STDERR_BYTES = 8 * 1024
OBSERVATION_OUTER_EVENT_BYTES = 64 * 1024
OBSERVATION_JSON_DEPTH = 16
OBSERVATION_VIEW_STALE_SECONDS = 1.5

_MAX_INDEX = 2**63 - 1
type Index = Annotated[int, Field(ge=0, le=_MAX_INDEX)]
type ErrorCode = Literal["binding", "interrupted", "invalid", "limit", "source", "cancelled"]


class ObservationError(ValueError):
    """A safe diagnostic. Never attach raw frames, command arguments or private data."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(f"observation-{code}")
        self.code = code


class ObservationRequest(Record):
    source: FactSource
    next_fact: Index
    lease_ms: int = Field(ge=200, le=30_000)
    page_limit: int = Field(default=FACT_PAGE_LIMIT, ge=1, le=FACT_PAGE_LIMIT)

    def arguments(self) -> tuple[str, str]:
        return "--follow", self.model_dump_json()


class Ready(Record):
    source: FactSource
    requested_start: Index
    protocol: Literal["factory-observation/1"]


class View(Record):
    control: ObservationView
    artifact_head: Index


class Pulse(Record):
    pass


class End(Record):
    reason: Literal["lease"]
    sent_until: Index


class _Frame(Record):
    seq: Index


class ReadyFrame(_Frame):
    kind: Literal["ready"]
    payload: Ready


@dataclass(frozen=True)
class _Ingress:
    # Local timing is neither wire data nor part of the snapshot's identity.
    at: float | None = field(default=None, compare=False)


class ViewFrame(_Frame):
    kind: Literal["view"]
    payload: View
    _ingress: _Ingress = PrivateAttr(default_factory=_Ingress)

    @property
    def received_at(self) -> float | None:
        return self._ingress.at


class PageFrame(_Frame):
    kind: Literal["page"]
    payload: FactPage


class PulseFrame(_Frame):
    kind: Literal["pulse"]
    payload: Pulse


class EndFrame(_Frame):
    kind: Literal["end"]
    payload: End


type ObservationFrame = Annotated[
    ReadyFrame | ViewFrame | PageFrame | PulseFrame | EndFrame,
    Field(discriminator="kind"),
]

_FRAMES: TypeAdapter[ObservationFrame] = TypeAdapter(ObservationFrame)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for key, value in pairs:
        if key in values:
            raise ObservationError("invalid")
        values[key] = value
    return values


def _constant(_: str) -> object:
    raise ObservationError("invalid")


def _json_room(value: object, remaining: int, depth: int = 0) -> int:
    """Check nesting, finite numbers and the minimum encoded size before serialization."""
    if remaining <= 0 or depth > OBSERVATION_JSON_DEPTH:
        raise ObservationError("limit")
    if isinstance(value, dict):
        remaining -= len(value) + max(0, len(value) - 1) + 2
        for key, item in value.items():
            remaining = _json_room(key, remaining, depth + 1)
            remaining = _json_room(item, remaining, depth + 1)
    elif isinstance(value, list | tuple):
        remaining -= max(0, len(value) - 1) + 2
        for item in value:
            remaining = _json_room(item, remaining, depth + 1)
    elif isinstance(value, str):
        remaining -= len(value) + 2
    else:
        if isinstance(value, float) and not math.isfinite(value):
            raise ObservationError("invalid")
        remaining -= 1
    if remaining < 0:
        raise ObservationError("limit")
    return remaining


def _validate_json(raw: bytes) -> None:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant)
        _json_room(value, FACT_FRAME_BYTES)
    except ObservationError:
        raise
    except ValueError, RecursionError:
        raise ObservationError("invalid") from None


def parse_observation_request(arg: str) -> ObservationRequest:
    try:
        if len(arg) >= FACT_FRAME_BYTES:
            raise ObservationError("limit")
        raw = arg.encode("utf-8")
        if len(raw) >= FACT_FRAME_BYTES:
            raise ObservationError("limit")
        _validate_json(raw)
        return ObservationRequest.model_validate_json(raw)
    except UnicodeError, ValidationError:
        raise ObservationError("invalid") from None


def encode_observation_frame(frame: ObservationFrame) -> bytes:
    try:
        _json_room(frame.model_dump(mode="json"), FACT_FRAME_BYTES - 1)
        raw = frame.model_dump_json().encode("utf-8") + b"\n"
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, ObservationError):
            raise
        raise ObservationError("invalid") from None
    if len(raw) > FACT_FRAME_BYTES:
        raise ObservationError("limit")
    return raw


def _check_view_binding(control: ObservationView, source: FactSource) -> None:
    if control.run_id != source.address.run_id or any(
        lease.run_id != source.address.run_id for lease in control.worker_requests
    ):
        raise ObservationError("binding")
    scope = control.worker_scope
    if scope is not None and (scope.address, scope.resource_id, scope.start_attempt_id) != (
        source.address,
        source.resource_id,
        source.start_attempt_id,
    ):
        raise ObservationError("binding")
    # Native task tickets name their own checkout. Their address and parent start still match.
    if any(
        (worker.ticket.scope.address, worker.ticket.scope.start_attempt_id)
        != (source.address, source.start_attempt_id)
        for worker in control.worker_evidence
    ):
        raise ObservationError("binding")
    _check_receipt(control.start_receipt, source)


def _check_receipt(receipt: StartReceipt | None, source: FactSource) -> None:
    if receipt is not None and (receipt.run_id, receipt.resource_id, receipt.start_attempt_id) != (
        source.address.run_id,
        source.resource_id,
        source.start_attempt_id,
    ):
        raise ObservationError("binding")


class ObservationDecoder:
    """Decode one command's stdout. The transport owns cancellation, stderr and EOF."""

    def __init__(self, request: ObservationRequest) -> None:
        self.request = request
        self._line = bytearray()
        self._line_at: float
        self._seq = 0
        self._position = request.next_fact
        self._head = request.next_fact
        self._artifact_head = 0
        self._view = False
        self._journal = False
        self._ended = False
        self._failure: ErrorCode | None = None

    def feed(self, chunk: bytes, *, received_at: float | None = None) -> Iterator[ObservationFrame]:
        """Consume each yielded frame in order before reading another chunk."""
        # The transport may wait for a writable slot before advancing this iterator.
        return self._decode(chunk, time.monotonic() if received_at is None else received_at)

    def _decode(self, chunk: bytes, received_at: float) -> Iterator[ObservationFrame]:
        if self._failure is not None:
            raise ObservationError(self._failure)
        try:
            if len(chunk) > OBSERVATION_CHUNK_BYTES:
                raise ObservationError("limit")
            offset = 0
            while offset < len(chunk):
                if self._failure is not None:
                    raise ObservationError(self._failure)
                if self._ended:
                    raise ObservationError("invalid")
                newline = chunk.find(b"\n", offset)
                stop = newline if newline >= 0 else len(chunk)
                if len(self._line) + stop - offset >= FACT_FRAME_BYTES:
                    raise ObservationError("limit")
                if not self._line:
                    self._line_at = received_at
                self._line.extend(chunk[offset:stop])
                if newline < 0:
                    break
                raw = bytes(self._line)
                self._line.clear()
                offset = newline + 1
                _validate_json(raw)
                try:
                    frame = _FRAMES.validate_json(raw)
                except ValidationError:
                    raise ObservationError("invalid") from None
                self._accept(frame)
                if isinstance(frame, ViewFrame):
                    frame._ingress = _Ingress(self._line_at)
                yield frame
        except ObservationError as exc:
            self._failure = exc.code
            self._line.clear()
            raise

    def finish(self, returncode: int) -> None:
        """Call at EOF with the verified command status. End alone is provisional."""
        if self._failure is not None:
            raise ObservationError(self._failure)
        if self._line or not self._ended or returncode != 0:
            self._line.clear()
            self._failure = "interrupted"
            raise ObservationError("interrupted")

    def cancel(self) -> None:
        """Discard this decoder after the owner fences this particular session."""
        self._line.clear()
        self._failure = "cancelled"

    def _accept(self, frame: ObservationFrame) -> None:
        if frame.seq != self._seq or (self._seq == 0) != isinstance(frame, ReadyFrame):
            raise ObservationError("invalid")
        match frame:
            case ReadyFrame(payload=ready):
                if ready.source != self.request.source or ready.requested_start != self._position:
                    raise ObservationError("binding")
            case ViewFrame(payload=view):
                self._check_view(view)
            case PageFrame(payload=page):
                if (
                    not self._journal
                    or not page.facts
                    or len(page.facts) > self.request.page_limit
                    or page.start != self._position
                    or page.head < self._head
                ):
                    raise ObservationError("invalid")
                run_id = self.request.source.address.run_id
                if any(
                    fact.source_id != ledger_source_id(run_id, index)
                    for index, fact in enumerate(page.facts, start=page.start)
                ):
                    raise ObservationError("binding")
                self._position, self._head = page.end, page.head
            case PulseFrame():
                if not self._view or self._head != self._position:
                    raise ObservationError("invalid")
            case EndFrame(payload=end):
                if not self._view or end.sent_until != self._position:
                    raise ObservationError("invalid")
                self._ended = True
        self._seq += 1

    def _check_view(self, view: View) -> None:
        control = view.control
        _check_view_binding(control, self.request.source)
        journal = control.journal is not None
        if (
            control.model_fields_set != set(ObservationView.model_fields)
            or control.process not in {"unstarted", "alive", "unknown", "exited"}
            or journal != (control.journal_status is not None)
            or not journal
            and (
                self._journal or self._position or view.artifact_head or control.result is not None
            )
            or view.artifact_head < self._artifact_head
        ):
            raise ObservationError("invalid")
        self._view, self._journal, self._artifact_head = True, journal, view.artifact_head


@contextmanager
def observation_deadline(lease_ms: int) -> Iterator[float]:
    """Set a kernel deadline for this dedicated foreground process, including blocked output."""
    if not hasattr(signal, "setitimer"):
        raise ObservationError("source")
    duration = lease_ms / 1_000
    timer = signal.SIGALRM
    previous = signal.signal(timer, signal.SIG_DFL)
    start = time.monotonic()
    try:
        signal.setitimer(signal.ITIMER_REAL, duration)
        previous_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {timer})
        try:
            yield start + duration - min(duration / 4, 0.25)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
    finally:
        signal.signal(timer, previous)
