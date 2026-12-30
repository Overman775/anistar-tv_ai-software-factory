"""Control must fence snapshots by byte arrival, even when decoding is backpressured."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from factory.contracts.runs import FactPage, FactSource, LedgerFact, RunAddress, ledger_source_id
from factory.isolated_runs import observation_stream
from factory.isolated_runs.contracts import JournalStatus
from factory.isolated_runs.observation_stream import (
    End,
    EndFrame,
    ObservationDecoder,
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
    encode_observation_frame,
)
from factory.isolated_runs.observation_transport import ObservationSession, observation_session
from factory.isolated_runs.receiver_records import ObservationView

pytestmark = pytest.mark.level("unit")


def _request() -> ObservationRequest:
    return ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id="/fixture",
        ),
        next_fact=0,
        lease_ms=4_000,
    )


def _ready(request: ObservationRequest) -> ReadyFrame:
    return ReadyFrame(
        kind="ready",
        seq=0,
        payload=Ready(source=request.source, requested_start=0, protocol="factory-observation/1"),
    )


def _view(request: ObservationRequest, seq: int) -> ViewFrame:
    return ViewFrame(
        kind="view",
        seq=seq,
        payload=View(
            control=ObservationView(
                run_id=request.source.address.run_id,
                process="alive",
                journal="journal",
                journal_status=JournalStatus(revision=seq, status="active", nodes={}, answers={}),
            ),
            artifact_head=0,
        ),
    )


def _chunk(*frames: ObservationFrame) -> bytes:
    return b"".join(map(encode_observation_frame, frames))


@pytest.mark.parametrize("layout", ["queued", "coalesced", "fragmented"])
def test_view_keeps_first_byte_time_across_backpressure(
    monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    request = _request()
    ready = _ready(request)
    first = _view(request, 1)
    pulse = PulseFrame(kind="pulse", seq=2, payload=Pulse())
    old = _view(request, 3)
    fact = LedgerFact(
        source_id=ledger_source_id(request.source.address.run_id, 0),
        kind="reserved",
        data={"at": 1},
    )
    page = PageFrame(kind="page", seq=4, payload=FactPage(start=0, head=1, facts=(fact,)))
    fresh = _view(request, 5)
    end = EndFrame(kind="end", seq=6, payload=End(reason="lease", sent_until=1))
    prefix = _chunk(ready, first, pulse)
    encoded = encode_observation_frame(old)
    tail = _chunk(page, fresh, end)
    now = 10.0
    monkeypatch.setattr(observation_stream, "time", SimpleNamespace(monotonic=lambda: now))

    async def exercise() -> None:
        nonlocal now
        release = asyncio.Event()

        async def execute(output: ObservationSession) -> int:
            output.started()
            if layout == "queued":
                await output.stdout(prefix)
                await output.stdout(encoded)
            elif layout == "coalesced":
                await output.stdout(prefix + encoded)
            else:
                await output.stdout(prefix + encoded[:1])
            await release.wait()
            if layout == "fragmented":
                await output.stdout(encoded[1:-1])
                await output.stdout(encoded[-1:] + tail)
            else:
                await output.stdout(tail)
            return 0

        async with observation_session(request, execute) as reader:
            assert await reader.receive() == ready
            if layout == "queued":
                assert await reader.receive() == first
                assert await reader.receive() == pulse
                await reader._readable.wait()
                assert reader._slot == old
            now = 11.0
            release.set()
            if layout != "queued":
                assert await reader.receive() == first
                assert await reader.receive() == pulse
            before = await reader.receive()
            assert isinstance(before, ViewFrame) and before == old
            assert before.received_at == 10.0
            assert encode_observation_frame(before) == encoded
            assert await reader.receive() == page
            after = await reader.receive()
            assert isinstance(after, ViewFrame) and after == fresh
            assert after.received_at == 11.0
            assert await reader.receive() == end
            assert await reader.receive() is None

    asyncio.run(exercise())


@pytest.mark.parametrize("key", ["received_at", "_ingress"])
def test_receiver_cannot_supply_control_ingress_time(key: str) -> None:
    request = _request()
    decoder = ObservationDecoder(request)
    injected = _view(request, 1).model_dump(mode="json") | {key: 999.0}
    data = encode_observation_frame(_ready(request)) + json.dumps(injected).encode() + b"\n"
    with pytest.raises(ObservationError, match="observation-invalid"):
        list(decoder.feed(data))
