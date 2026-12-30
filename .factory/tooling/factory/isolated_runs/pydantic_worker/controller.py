"""Controller side of one private Local invocation. No Factory socket reaches a tool."""

import hashlib
import time
from collections.abc import Callable
from pathlib import Path

import httpx2

from factory.isolated_runs import macos_worker as local
from factory.isolated_runs.pydantic_worker.agent import AuthorReport, run_agent
from factory.isolated_runs.pydantic_worker.policy import Assignment
from factory.isolated_runs.pydantic_worker.provider import Meter, RequestStopped
from factory.isolated_runs.pydantic_worker.workspace import private_workspace
from factory.runtime.observability.usage import DirectRequest


def receive_packet(
    address: dict[str, object],
    expected: str,
    exchange: Callable[[dict[str, object]], object],
    stopped: Callable[[], bool],
) -> str:
    target = {key: address[key] for key in ("node_id", "dispatch_id")}
    parts: list[str] = []
    received = None
    while not stopped():
        chunk = len(parts) + 1
        reply = exchange({**target, "action": "read-packet", "chunk": chunk, "received": received})
        if (
            not isinstance(reply, dict)
            or reply.get("ordinal") != chunk
            or not isinstance(reply.get("content"), str)
            or not isinstance(reply.get("acknowledgement"), str)
        ):
            raise ValueError("Invalid assignment chunk")
        parts.append(reply["content"])
        received = reply["acknowledgement"]
        if reply["next"] is not None:
            if reply["next"] != chunk + 1:
                raise ValueError("Assignment chunk order differs")
            continue
        packet = "".join(parts)
        if (
            chunk != reply["total"]
            or hashlib.sha256(packet.encode()).hexdigest() != expected
            or stopped()
        ):
            raise ValueError("Assignment changed before acknowledgement")
        confirmed = exchange(
            {
                **target,
                "action": "ack-packet",
                "received": received,
                "materials": reply["materials"],
            }
        )
        if confirmed != {"dispatch": address["dispatch_id"], "status": "acknowledged"}:
            raise ValueError("Assignment was not acknowledged")
        return packet
    raise RequestStopped("Revoked before packet delivery")


def report_draft(
    address: dict[str, object], assignment: Assignment, report: AuthorReport
) -> dict[str, object]:
    return {
        **report.model_dump(exclude_none=True),
        **{key: address[key] for key in ("run_id", "node_id", "dispatch_id")},
        "source_hash": assignment.source_hash,
        "terminal": True,
        "outcome": report.outcome,
        "checks": [],
    }


async def invoke(
    request: dict[str, object],
    address: dict[str, object],
    helper: dict[str, object],
    packet_hash: str,
    api_key: str,
    stopped: Callable[[], bool],
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> int:
    assignment = Assignment.model_validate(request["pydantic"])
    invocation = Path(str(request["invocation"]))
    draft = Path(str(request["draft"]))
    operation = str(address["operation_key"])
    channel = str(local._socket_path(str(address["run_id"]), str(address["dispatch_id"])))
    started = time.time()
    local._atomic_json(
        invocation / "started.json", {**helper, "operation": operation}, create_only=True
    )

    def exchange(message: dict[str, object]) -> object:
        return local._mcp_send(channel, message, timeout=30)

    def record(rows: list[DirectRequest]) -> None:
        local._atomic_json(
            invocation / "requests.json",
            {"address": address, "requests": [row.model_dump(exclude_none=True) for row in rows]},
        )

    meter = Meter(
        assignment,
        str(address["handle"]),
        stopped,
        transport
        if transport is not None
        else httpx2.AsyncHTTPTransport(trust_env=False, retries=0),
        record,
    )
    workspace_started = False
    snapshot = None
    failure: str | None = None
    try:
        if bool(api_key) != (assignment.route.provider == "openrouter"):
            raise ValueError("Credential does not match the pinned route")
        prompt = receive_packet(address, packet_hash, exchange, stopped)
        with private_workspace(operation, invocation, draft) as backend:
            workspace_started = True
            report = await run_agent(prompt, backend, api_key, meter)
        if stopped():
            raise RequestStopped("Revoked before handoff")
        receipt = exchange({"draft": report_draft(address, assignment, report), "receipt_ids": []})
        if (
            not isinstance(receipt, dict)
            or receipt.get("dispatch_id") != address["dispatch_id"]
            or not receipt.get("report_id")
            or stopped()
        ):
            raise ValueError("Draft was not received")
        snapshot, error = local._snapshot_result(draft, Path(str(request["snapshot"])), invocation)
        if error or stopped():
            raise ValueError("Snapshot unavailable")
    except Exception as exc:
        # Provider errors can contain prompts, credentials or tool output.
        failure = type(exc).__name__
    if workspace_started and not (invocation / "workspace-stopped").is_file():
        raise RuntimeError("Missing workspace cessation evidence")
    body: dict[str, object] = {
        "schema": 3,
        "address": address,
        "helper": helper,
        "status": "completed" if failure is None else "failed",
        "ended": True,
        "exit_code": 0 if failure is None else 1,
        "protocol_error": failure,
        "snapshot": snapshot if failure is None else None,
        "started_at": started,
        "ended_at": time.time(),
        "workspace": "removed" if workspace_started else "uncreated",
        "pydantic_requests": [row.model_dump(exclude_none=True) for row in meter.rows],
    }
    body["proof_id"] = local._digest_json(body)
    local._atomic_json(invocation / "result.json", body, create_only=True)
    return 0 if failure is None else 1
