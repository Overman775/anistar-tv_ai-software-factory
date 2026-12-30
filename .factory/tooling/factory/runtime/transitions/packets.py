"""Issue native assignments and authenticate delivery and receipt for the bound worker."""

from __future__ import annotations

from typing import Any

from factory.runtime.contracts import Dispatch, Node, PacketRef, State, agent_key
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.packets.content import (
    PacketDocument,
    acknowledgement,
    confirm_delivery,
    file_acknowledgement,
    freeze_packet,
    material_digest,
    materialize_packet,
    packet_bootstrap,
    packet_chunks,
    packet_confirmed,
    packet_diagnostics,
    packet_response,
    read_packet_document,
    record_served,
    serve_chunk,
)
from factory.runtime.packets.delivery import VerifiedContinuity
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling.assignment import implement_packet
from factory.runtime.workflow_config import check_capabilities, check_config
from factory.runtime.workflow_core import Invalid, acceptance_guard, digest, require


def packet(journal: RunJournal, node_id: str) -> dict[str, Any]:
    """Materialize native instructions; caller performs actual host dispatch."""
    with journal.locked():
        s = journal.read()
        require(s["status"] == "active", "Run is not active")
        check_config(s)
        n = next(n for n in s["graph"]["nodes"] if n["id"] == node_id)
        v = s["nodes"][node_id]
        require(v["status"] in {"reserved", "running"}, "Reserve node before packet")
        profile = s["config"]["profiles"][s["graph"]["agents"][agent_key(n)]["profile"]]
        require(profile["runner"] == "native", "Use ACP prepare for ACP profile")
        check_capabilities(profile, n)
        task = s["graph"]["tasks"][n["task"]]
        journal.check_sources(s, task)
        packet = acceptance_guard(implement_packet, s, node_id)
        document = PacketDocument.from_value(packet)
        name = f".factory/memory/history/{s['run_id']}/packets/{v['dispatch_id']}-{digest(document.content)}.md"
        journal.runs.store_artifact(
            journal.root,
            s["run_id"],
            Artifact(
                name,
                "inline-packet",
                document.content,
                node_id,
                v["dispatch_id"],
                document=document.packet,
            ),
        )
        return packet


def prepare_packet(
    journal: RunJournal,
    node_id: str,
    *,
    with_diagnostics: bool = False,
    continuity: VerifiedContinuity | None = None,
    pilot_tool: bool = False,
    runner: str = "native",
) -> dict[str, Any]:
    """Freeze one assignment and return its worker bootstrap."""
    with journal.locked():
        s = journal.read()
        n, v = packet_dispatch(journal, s, node_id, runner=runner)
        already_prepared = "packet_file" in v
        meta, document = freeze_packet(
            journal.root,
            s,
            n,
            v,
            packets=journal.packets,
            history=journal.history,
            continuity=continuity,
            pilot_tool=pilot_tool,
        )
        if not already_prepared:
            v["packet_receipt"] = meta["dispatch_id"]
            journal.save_artifacts(
                s,
                "packet_prepared",
                (
                    Artifact(
                        meta["path"],
                        "packet",
                        document.content,
                        node_id,
                        v["dispatch_id"],
                        document=document.packet,
                    ),
                ),
                node=node_id,
                dispatch_id=v["dispatch_id"],
            )
        bootstrap = packet_bootstrap(journal.root, s, n, meta)
        if with_diagnostics:
            native = runner == "native" and not pilot_tool and continuity is None
            return {
                "bootstrap": bootstrap,
                "diagnostics": packet_diagnostics(document, native_file=native),
            }
        return bootstrap


def packet_dispatch(
    journal: RunJournal, s: State, node_id: str, *, runner: str = "native"
) -> tuple[Node, Dispatch]:
    require(s["status"] == "active", "Run is not active")
    require(s["workspace"] == str(journal.root), "Packet workspace mismatch")
    check_config(s)
    n = next((n for n in s["graph"]["nodes"] if n["id"] == node_id), None)
    if n is None or node_id not in s["nodes"]:
        raise Invalid("Unknown packet node")
    v = s["nodes"][node_id]
    require(v["status"] in {"reserved", "running"}, "Reserve node before packet")
    agent = s["graph"]["agents"][agent_key(n)]
    profile = s["config"]["profiles"][agent["profile"]]
    require(
        v["profile"] == agent["profile"] and v["role"] == agent["role"],
        "Packet assignment profile mismatch",
    )
    require(profile["runner"] == runner, f"Packet requires {runner} profile")
    check_capabilities(profile, n)
    journal.check_sources(s, s["graph"]["tasks"][n["task"]])
    return n, v


def _bound_packet(
    journal: RunJournal,
    state: State,
    node_id: str,
    bootstrap: object,
    recipient: str | None,
    runner: str,
    *,
    require_file: bool = False,
) -> tuple[Dispatch, PacketRef, str, PacketDocument]:
    node, dispatch = packet_dispatch(journal, state, node_id, runner=runner)
    handle = packet_recipient(dispatch, recipient)
    meta = dispatch.get("packet_file")
    if meta is None:
        raise Invalid("Prepare packet first")
    document = read_packet_document(
        journal.root,
        state,
        node,
        meta,
        bootstrap,
        packets=journal.packets,
        history=journal.history,
        require_file=require_file,
    )
    journal.diagnostic_attempt = (node_id, meta["dispatch_id"])
    return dispatch, meta, handle, document


def issue_file(
    journal: RunJournal, node_id: str, bootstrap: object, *, recipient: str
) -> dict[str, Any]:
    """Expose the bound Native snapshot once. Ordinary reads never update the ledger."""
    with journal.locked(wait=True):
        dispatch, meta, handle, document = _bound_packet(
            journal, journal.read(), node_id, bootstrap, recipient, "native"
        )
        data = document.content
        receipt = file_acknowledgement(meta, handle, document)
        path = materialize_packet(journal.root, meta, data)
        response = {
            "path": meta["path"],
            "read_path": str(path),
            "sha256": meta["sha256"],
            "content_bytes": len(data),
            "lines": data.count(b"\n") + int(not data.endswith(b"\n")),
            "acknowledgement": receipt,
            "binding": dispatch["status"],
            "ready_for_work": packet_confirmed(dispatch),
        }
        packet_response(response)
        record_served(journal.root, meta, 1, 1, handle, packets=journal.packets)
        return response


def read_packet_locked(
    journal: RunJournal,
    state: State,
    node_id: str,
    bootstrap: object,
    chunk: int,
    received: str | None = None,
    *,
    recipient: str | None = None,
    runner: str = "native",
) -> dict[str, Any]:
    """Serve one bounded chunk; only an acknowledged response advances delivery."""
    v, expected, handle, document = _bound_packet(
        journal, state, node_id, bootstrap, recipient, runner
    )
    chunks = packet_chunks(document.delivery_content())
    total = len(chunks)
    require(type(chunk) is int and 1 <= chunk <= total, "Invalid packet chunk")
    content = chunks[chunk - 1]
    response = {
        "ordinal": chunk,
        "total": total,
        "next": chunk + 1 if chunk < total else None,
        "content": content,
        "content_bytes": len(content.encode("utf-8")),
        "acknowledgement": acknowledgement(expected, handle, chunks, chunk),
        "materials": material_digest(document.packet) if chunk == total else None,
        "binding": v["status"],
        "ready_for_work": packet_confirmed(v),
    }
    packet_response(response)
    serve_chunk(journal.root, expected, chunks, chunk, received, handle, packets=journal.packets)
    return response


def packet_recipient(dispatch: Dispatch, recipient: str | None) -> str:
    handle = dispatch.get("handle")
    if dispatch["status"] != "running" or not handle:
        raise Invalid("Bind actual recipient before reading or confirming packet")
    require(recipient is None or recipient == handle, "Packet recipient mismatch")
    return handle


def confirm_packet_locked(
    journal: RunJournal,
    state: State,
    node_id: str,
    bootstrap: object,
    received: str = "",
    materials: str = "",
    *,
    recipient: str | None = None,
    runner: str = "native",
    native_file: bool = False,
) -> None:
    dispatch, expected, handle, document = _bound_packet(
        journal, state, node_id, bootstrap, recipient, runner, require_file=native_file
    )
    volume = confirm_delivery(
        journal.root,
        expected,
        document,
        received,
        materials,
        handle,
        packets=journal.packets,
        native_file=native_file,
    )
    if packet_confirmed(dispatch):
        return
    dispatch["confirmed_packet_sha256"] = expected["sha256"]
    journal.save(
        state,
        "packet_confirmed",
        node=node_id,
        dispatch_id=expected["dispatch_id"],
        sha256=expected["sha256"],
        handle=handle,
        delivery=volume,
    )


def protected_packet_prompt(
    dispatch: Dispatch,
    *,
    assignment: tuple[str, str] | None = None,
    retained_context: bool = False,
    questions: bool = True,
) -> str:
    """Bootstrap the attempt's ordered packet on its protected worker socket."""
    packet = dispatch.get("packet_file")
    require(
        assignment is not None
        or (packet is not None and dispatch.get("packet_receipt") == dispatch.get("dispatch_id")),
        "Protected prompt has no registered packet",
    )
    if assignment is None:
        assert packet is not None
        assignment = packet["run_id"], packet["node_id"]
    run, node = assignment
    address = " Pass this assignment's dispatch_id on every tool call." if packet is None else ""
    retained = (
        " Include retained_ack with the final acknowledgement of your preceding assignment. "
        "Use only the receipt already present in this session. If unavailable, report missing "
        "context and stop without acting."
        if retained_context
        else ""
    )
    question_help = (
        " Proceed with the assignment once the packet is acknowledged. If a specific "
        "unresolved decision requires the owner before you can proceed, use ask with text "
        "and a stable request_id, then wait for the answer. Acknowledge the answer with "
        "ack_answer, passing the response's question as question_id, command as command_id, "
        "and proof_file."
        if questions
        else ""
    )
    return (
        f"# Factory assignment {node}\n\n"
        f"Run `{run}`, dispatch `{dispatch['dispatch_id']}`.\n\n"
        f"Use factory_dispatch action read_packet with chunk 1.{address}{retained} "
        "Follow next in order, passing each acknowledgement as received. In a scriptable "
        "tool host, loop over several sequential reads per turn. Display the full content "
        "in small batches and reread any truncated parts. Only after reading the entire "
        "packet, call ack_packet with received set to the last acknowledgement and "
        "materials from the last response. Wait for "
        f"confirmation before working or submitting.{question_help}\n"
    )
