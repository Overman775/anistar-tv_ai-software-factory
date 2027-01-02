"""Frozen packet file mechanics; callers own ledger locking and transitions."""

import json
import os
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.context.context import WORKER_PROFILE_FIELDS
from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_file
from factory.runtime import upstream
from factory.runtime.agent_commands import command_shell, factory_command
from factory.runtime.contracts import (
    DeliveryVolume,
    Dispatch,
    Node,
    PacketRef,
    State,
    agent_key,
)
from factory.runtime.history import report_history
from factory.runtime.history.artifact_ref import Artifact, binary_references
from factory.runtime.history.document import render
from factory.runtime.history.history_repository import HistoryRepository
from factory.runtime.packets.delivery import CorrectionDelivery, PacketDelivery, VerifiedContinuity
from factory.runtime.packets.repository import PacketRepository
from factory.runtime.reports import finish_requirements
from factory.runtime.scheduling import judge_evidence
from factory.runtime.scheduling.assignment import (
    ImplementPacket,
    dependency_results,
    implement_packet,
    projected_source,
    projected_task,
    regression_check_ids,
    validate_packet,
)
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    digest,
    graph_identity,
    require,
)
from factory.validation import validation_message

PACKET_REFERENCE = TypeAdapter[PacketRef](PacketRef)
PACKET_CONTENT_LIMIT = 5500
PACKET_RESPONSE_LIMIT = 12000
PILOT_TOOL_REPORT_COMMAND = (
    "Use factory_dispatch with action submit_report, draft and receipt_ids. "
    "Use the returned immutable report ID."
)


def delivery_state(
    root: Path, meta: PacketRef, total: int, recipient: str | None = None
) -> dict[str, int]:
    return current_database().packets.delivery_state(root, meta, total, recipient)


@dataclass(frozen=True)
class PacketDocument:
    packet: ImplementPacket
    content: bytes

    @classmethod
    def from_value(cls, raw: object) -> PacketDocument:
        packet = acceptance_guard(validate_packet, raw)
        return cls(packet, render(packet))

    def artifact(self, name: str, *, inline: bool = False) -> Artifact:
        return Artifact(
            name,
            "inline-packet" if inline else "packet",
            self.content,
            self.packet["node_id"],
            self.packet["dispatch_id"],
            document=self.packet,
        )

    def attachments(self, state: State) -> Iterator[Artifact]:
        if evidence := self.packet.get("judge_evidence"):
            yield from judge_evidence.attachments(state, evidence)

    def artifacts(self, state: State, name: str) -> Iterator[Artifact]:
        yield self.artifact(name)
        yield from self.attachments(state)

    def delivery_content(self) -> bytes:
        correction = self.packet.get("correction_delivery")
        if correction is None:
            return self.content
        retained = set(correction["retained_paths"])
        return render(
            {
                **self.packet,
                "instructions": [
                    entry for entry in self.packet["instructions"] if entry["path"] not in retained
                ],
                "correction_delivery": {
                    **correction,
                    "canonical_sha256": digest(self.content),
                    "instruction": (
                        "Retain only the listed retained paths from the acknowledged parent. "
                        "Remove the listed removed paths and apply this assignment, including "
                        "the new or changed instructions, as current."
                    ),
                },
            }
        )


def _bound_continuity(
    state: State, node: Node, dispatch: Dispatch, proof: VerifiedContinuity
) -> bool:
    agent = agent_key(node)
    session = state["sessions"].get(agent)
    return (
        dispatch["status"] == "running"
        and dispatch.get("dispatch_id") == proof.dispatch_id
        and dispatch.get("handle") == proof.recipient
        and proof.parent["run_id"] == state["run_id"]
        and proof.parent["node_id"] == node["id"]
        and session is not None
        and session["handle"] == proof.recipient
        and state["handle_owners"].get(proof.recipient) == agent
        and state.get("epochs", {}).get(agent, 0) == proof.epoch
    )


def _correction_parent(
    root: Path,
    state: State,
    node: Node,
    dispatch: Dispatch,
    proof: VerifiedContinuity,
    packets: PacketRepository,
    history: HistoryRepository,
) -> PacketDocument | None:
    if not _bound_continuity(state, node, dispatch, proof):
        return None
    parent = proof.parent
    repair = dispatch.get("repair")
    if (
        repair is None
        or repair["task_id"] != node["task"]
        or repair["author_dispatch_id"] != parent["dispatch_id"]
    ):
        return None
    previous_attempt = next(
        (
            snapshot
            for event in reversed(state["events"])
            if event["event"] == "invalidated"
            and event.get("node") == node["id"]
            and (snapshot := event.get("previous")) is not None
            and snapshot.get("dispatch_id") == parent["dispatch_id"]
        ),
        None,
    )
    if previous_attempt is None or (
        previous_attempt.get("packet_file") != parent
        or previous_attempt.get("profile") != dispatch.get("profile")
        or previous_attempt.get("role") != dispatch.get("role")
    ):
        return None
    previous_binding = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "bound"
            and event.get("handle") == proof.recipient
            and event.get("dispatch_id") != proof.dispatch_id
        ),
        None,
    )
    if previous_binding is None or (
        previous_binding.get("node") != parent["node_id"]
        or previous_binding.get("dispatch_id") != parent["dispatch_id"]
    ):
        return None
    confirmed = any(
        event["event"] == "packet_confirmed"
        and event.get("node") == parent["node_id"]
        and event.get("dispatch_id") == parent["dispatch_id"]
        and event.get("sha256") == parent["sha256"]
        and event.get("handle") == proof.recipient
        for event in state["events"]
    )
    if not confirmed or state.get("packet_hashes", {}).get(parent["path"]) != parent["sha256"]:
        return None
    previous = PacketDocument.from_value(
        history.document(root, state["run_id"], parent["path"], parent["sha256"], "packet")
    )
    require(previous.content == packets.read_packet(root, parent), "Parent packet content mismatch")
    total = len(packet_chunks(previous.delivery_content()))
    receipt = packets.delivery_state(root, parent, total, proof.recipient)
    if receipt["acknowledged"] != total:
        return None
    return previous


def _compact_correction(
    document: PacketDocument, previous: PacketDocument, proof: VerifiedContinuity
) -> PacketDocument:
    current, prior = document.packet, previous.packet
    if (
        current["run_id"] != prior["run_id"]
        or current["workspace"] != prior["workspace"]
        or current["node_id"] != prior["node_id"]
        or current["task_id"] != prior["task_id"]
        or current["role"] != prior["role"]
        or current["profile"] != prior["profile"]
        or current["model"] != prior["model"]
    ):
        return document
    old = {entry["path"]: entry for entry in prior["instructions"]}
    new = {entry["path"]: entry for entry in current["instructions"]}
    correction: CorrectionDelivery = {
        "parent": proof.parent,
        "recipient": proof.recipient,
        "epoch": proof.epoch,
        "retained_paths": [path for path, entry in new.items() if old.get(path) == entry],
        "removed_paths": sorted(old.keys() - new.keys()),
    }
    candidate = PacketDocument.from_value({**current, "correction_delivery": correction})
    return candidate if len(candidate.delivery_content()) < len(document.content) else document


def freeze_packet(
    root: Path,
    s: State,
    n: Node,
    v: Dispatch,
    *,
    packets: PacketRepository | None = None,
    history: HistoryRepository | None = None,
    pilot_tool: bool = False,
    managed_linux: bool = False,
    continuity: VerifiedContinuity | None = None,
) -> tuple[PacketRef, PacketDocument]:
    """Freeze a validated dispatch under the caller's ledger lock."""
    node_id = n["id"]
    task = s["graph"]["tasks"][n["task"]]
    if pilot_tool or managed_linux:
        finish_requirements.require_managed_checks(
            v["assignment"]["requirements"]["allowed_checks"]
        )
    rel = f".factory/memory/state/{s['run_id']}-{node_id}-{v['dispatch_id']}.packet.md"
    p = storage_file(root, rel)
    existing = v.get("packet_file")
    if existing is not None:
        document = read_packet_document(
            root, s, n, existing, existing, packets=packets, history=history
        )
        correction = document.packet.get("correction_delivery")
        if correction is not None:
            require(
                continuity is not None
                and _bound_continuity(s, n, v, continuity)
                and continuity.parent == correction["parent"]
                and continuity.recipient == correction["recipient"]
                and continuity.epoch == correction["epoch"],
                "Frozen correction requires the same verified retained context",
            )
        return existing, document
    require(not p.exists(), "Packet path already exists; reconcile artifact")
    packet = acceptance_guard(
        implement_packet, s, node_id, managed_linux=managed_linux, pilot_tool=pilot_tool
    )
    if s["config"]["profiles"][v["profile"]]["runner"] == "pydantic":
        require(
            not pilot_tool
            and continuity is None
            and not packet.get("check_commands")
            and packet["finish_requirements"]["require_writes_ready"]
            and not packet["finish_requirements"]["required_checks"],
            "Pydantic needs a fresh assignment and separate engine checks",
        )
        packet["report_command"] = "Submit author evidence once with return_report."
    elif pilot_tool:
        packet["report_command"] = PILOT_TOOL_REPORT_COMMAND
    document = PacketDocument.from_value(packet)
    if continuity is not None:
        previous = _correction_parent(
            root,
            s,
            n,
            v,
            continuity,
            current_database().packets if packets is None else packets,
            current_database().history if history is None else history,
        )
        if previous is not None:
            document = _compact_correction(document, previous, continuity)
    meta = PACKET_REFERENCE.validate_python(
        {
            "path": rel,
            "sha256": digest(document.content),
            "run_id": s["run_id"],
            "node_id": node_id,
            "dispatch_id": v["dispatch_id"],
            "source_hash": s["graph"]["sources"][task["source"]]["hash"],
            "revision": str(s["revision"]),
        }
    )
    v["packet_file"] = meta
    s.setdefault("transport_artifacts", []).append(rel)
    s.setdefault("packet_hashes", {})[rel] = meta["sha256"]
    return meta, document


def materialize_packet(root: Path, meta: PacketRef, data: bytes) -> Path:
    p = storage_file(root, meta["path"])
    if p.exists():
        require(digest(file_reader.read_bytes(p)) == meta["sha256"], "Packet digest mismatch")
        return p
    fd, temp = tempfile.mkstemp(prefix=".packet-", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temp, p)
        except FileExistsError:
            raise Invalid("Packet path already exists; reconcile artifact") from None
    finally:
        os.unlink(temp)
    return p


def packet_chunks(data: bytes) -> list[str]:
    chunks = []
    start = 0
    while start < len(data):
        end = min(start + PACKET_CONTENT_LIMIT, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        chunks.append(data[start:end].decode("utf-8"))
        start = end
    return chunks


def packet_response(result: object) -> bytes:
    response = json.dumps({"ok": True, "result": result}, ensure_ascii=False, indent=2)
    encoded = response.encode("utf-8") + b"\n"
    require(len(encoded) <= PACKET_RESPONSE_LIMIT, "Packet response exceeds display limit")
    return encoded


def delivery_volume(document: PacketDocument, delivery: bytes, units: int) -> DeliveryVolume:
    correction = document.packet.get("correction_delivery")
    retained = set(correction["retained_paths"]) if correction is not None else set()
    return {
        "bytes": len(document.content),
        "delivery_bytes": len(delivery),
        "chunks": units,
        "retained_instruction_bytes": sum(
            len(entry["content"].encode("utf-8"))
            for entry in document.packet["instructions"]
            if entry["path"] in retained
        ),
    }


def packet_diagnostics(document: PacketDocument, *, native_file: bool) -> dict[str, object]:
    packet = document.packet
    sections = {key: len(render({key: value})) for key, value in packet.items()}
    instructions = {entry["path"]: len(render(entry)) for entry in packet["instructions"]}
    delivery = document.delivery_content()
    units = 1 if native_file else len(packet_chunks(delivery))
    return {
        **delivery_volume(document, delivery, units),
        "section_bytes": dict(sorted(sections.items(), key=lambda item: -item[1])),
        "largest_instructions": dict(sorted(instructions.items(), key=lambda item: -item[1])[:5]),
    }


def read_packet_document(
    root: Path,
    s: State,
    n: Node,
    expected: PacketRef,
    supplied: object,
    *,
    packets: PacketRepository | None = None,
    history: HistoryRepository | None = None,
    require_file: bool = False,
) -> PacketDocument:
    packets = current_database().packets if packets is None else packets
    v = s["nodes"][n["id"]]
    try:
        supplied = PACKET_REFERENCE.validate_python(supplied)
    except ValidationError as exc:
        raise Invalid(
            validation_message("Invalid packet bootstrap", exc, PACKET_REFERENCE)
        ) from None
    require(expected == supplied, "Packet bootstrap mismatch")
    require(
        expected["run_id"] == s["run_id"]
        and expected["node_id"] == n["id"]
        and expected["dispatch_id"] == v["dispatch_id"]
        and expected["revision"] == str(s["revision"]),
        "Stale packet identity",
    )
    task = s["graph"]["tasks"][n["task"]]
    require(
        expected["source_hash"] == s["graph"]["sources"][task["source"]]["hash"],
        "Packet source mismatch",
    )
    rel = f".factory/memory/state/{s['run_id']}-{n['id']}-{v['dispatch_id']}.packet.md"
    require(
        expected["path"] == rel and rel in s.get("transport_artifacts", []),
        "Packet ownership mismatch",
    )
    p = storage_file(root, rel)
    data = packets.read_packet(root, expected)
    if p.exists():
        require(digest(file_reader.read_bytes(p)) == expected["sha256"], "Packet digest mismatch")
    else:
        require(not require_file, "Read the bound packet again before confirmation")
    history = current_database().history if history is None else history
    document = PacketDocument.from_value(
        history.document(root, s["run_id"], rel, expected["sha256"], "packet")
    )
    require(document.content == data, "Packet content identity mismatch")
    packet = document.packet
    agent = s["graph"]["agents"][agent_key(n)]
    profile = s["config"]["profiles"][agent["profile"]]
    worker_profile = {k: value for k, value in profile.items() if k in WORKER_PROFILE_FIELDS}
    obligations = finish_requirements.requirements(
        s["config"]["_project"]["data"], n, task, agent["role"]
    )
    require(
        packet["workspace"] == str(root)
        and packet.get("run_id") == s["run_id"]
        and packet.get("node_id") == n["id"]
        and packet.get("dispatch_id") == v["dispatch_id"]
        and packet.get("source_hash") == expected["source_hash"]
        and packet.get("role") == v["role"]
        and packet.get("profile") == worker_profile
        and packet.get("model") == s["config"]["models"][profile["model"]]
        and packet.get("source") == projected_source(s["graph"]["sources"][task["source"]], task, n)
        and packet.get("source_resolutions", {}) == upstream.resolution_evidence(s, n["task"])
        and packet.get("node") == n
        and packet.get("task") == projected_task(task, n, obligations)
        and packet.get("finish_requirements") == obligations
        and packet.get("regression_check_ids") == regression_check_ids(task, n, agent["role"])
        and packet.get("assignment_sha256") == graph_identity(v["assignment"])
        and packet.get("dependency_results") == dependency_results(s, n),
        "Packet content identity mismatch",
    )
    if packet["role"] == "judge":
        require(
            packet.get("judge_evidence")
            == judge_evidence.capture(s, n, packet["dependency_results"]),
            "Judge evidence changed since packet capture",
        )
    if correction := packet.get("correction_delivery"):
        require(
            _bound_continuity(
                s,
                n,
                v,
                VerifiedContinuity(
                    correction["parent"],
                    expected["dispatch_id"],
                    correction["recipient"],
                    correction["epoch"],
                ),
            ),
            "Frozen correction recipient or session epoch changed",
        )
    for item in packet["dependency_results"].values():
        if "report_ref" in item:
            report_history.read(root, item["report_ref"], history=history)
    return document


def packet_confirmed(dispatch: Dispatch) -> bool:
    packet = dispatch.get("packet_file")
    return packet is not None and dispatch.get("confirmed_packet_sha256") == packet["sha256"]


def acknowledgement(meta: PacketRef, recipient: str, chunks: list[str], ordinal: int) -> str:
    identity = graph_identity([meta, recipient, ordinal, digest(chunks[ordinal - 1].encode())])
    return f"chunk:{ordinal}:{identity}"


def _save_delivery(
    root: Path,
    packets: PacketRepository,
    meta: PacketRef,
    recipient: str,
    before: PacketDelivery,
    after: PacketDelivery,
) -> None:
    if before != after:
        packets.save_receipt(root, meta, recipient, after)


def serve_chunk(
    root: Path,
    meta: PacketRef,
    chunks: list[str],
    ordinal: int,
    received: str | None,
    recipient: str,
    *,
    packets: PacketRepository | None = None,
) -> None:
    packets = current_database().packets if packets is None else packets
    expected = acknowledgement(meta, recipient, chunks, ordinal - 1) if ordinal > 1 else None
    require(received == expected, "Acknowledge the preceding chunk ordinal and digest")
    record_served(root, meta, len(chunks), ordinal, recipient, packets=packets)


def record_served(
    root: Path,
    meta: PacketRef,
    total: int,
    ordinal: int,
    recipient: str,
    *,
    packets: PacketRepository,
) -> None:
    progress = packets.delivery_state(root, meta, total, recipient)
    current = PacketDelivery(progress["served"], progress["acknowledged"])
    updated = current.serve(ordinal)
    _save_delivery(root, packets, meta, recipient, current, updated)


def material_digest(packet: ImplementPacket) -> str:
    return graph_identity(
        {
            "instructions": [[entry["path"], entry["sha256"]] for entry in packet["instructions"]],
            "report_references": [
                item["report_ref"]
                for item in packet["dependency_results"].values()
                if "report_ref" in item
            ],
        }
    )


def file_acknowledgement(meta: PacketRef, recipient: str, document: PacketDocument) -> str:
    require(
        "correction_delivery" not in document.packet
        and document.packet["report_command"] != PILOT_TOOL_REPORT_COMMAND,
        "Native files require a full, shared-workspace assignment",
    )
    return "file:" + graph_identity([meta, recipient, material_digest(document.packet)])


def confirm_delivery(
    root: Path,
    meta: PacketRef,
    document: PacketDocument,
    received: str,
    materials: str,
    recipient: str,
    *,
    packets: PacketRepository,
    native_file: bool,
) -> DeliveryVolume:
    if native_file:
        delivery = document.content
        final = 1
        require(
            received == file_acknowledgement(meta, recipient, document),
            "Confirm the bound file and mandatory material set",
        )
    else:
        delivery = document.delivery_content()
        chunks = packet_chunks(delivery)
        final = len(chunks)
        require(
            received == acknowledgement(meta, recipient, chunks, final)
            and materials == material_digest(document.packet),
            "Confirm final chunk ordinal/digest and mandatory material set",
        )
    if expected := binary_references(meta["run_id"], document.packet):
        packets.verify_attachments(root, meta["run_id"], expected)
    progress = packets.delivery_state(root, meta, final, recipient)
    current = PacketDelivery(progress["served"], progress["acknowledged"])
    updated = current.confirm(final)
    _save_delivery(root, packets, meta, recipient, current, updated)
    return delivery_volume(document, delivery, final)


def packet_bootstrap(root: Path, s: State, n: Node, meta: PacketRef) -> dict[str, Any]:
    args = [
        meta["node_id"],
        meta["path"],
        meta["sha256"],
        meta["run_id"],
        meta["dispatch_id"],
        meta["source_hash"],
        meta["revision"],
    ]
    shell = command_shell()
    recipient = s["nodes"][n["id"]].get("handle")
    if recipient:
        args.extend(["--recipient", recipient])
    config = s["config"]["_path"]
    command = factory_command(root, config, "workflow", "read-packet", *args, shell=shell)
    confirm = factory_command(root, config, "workflow", "confirm-packet", *args, shell=shell)
    return {
        **meta,
        "workspace": str(root),
        "role": s["nodes"][n["id"]]["role"],
        "recipient": recipient,
        "owns": n.get("owns", []),
        "stage": n["stage"],
        "read_command": command,
        "read_shell": shell,
        "confirm_command": confirm,
        "instruction": (
            "Run read_command in read_shell. Require complete JSON for this path and sha256. "
            "Read the entire UTF-8 file at read_path, including all mandatory materials. "
            "Use ordinary file reads. Keep the combined output of each reply within its "
            "display limit. Check coverage through the reported line count. For missing "
            "or truncated output, resume after the last complete range in smaller separate replies. "
            "If the gap is unclear, repeat the entire affected batch, even if the end is visible. "
            "Only then append --ack and the acknowledgement to confirm_command. "
            "Wait for success before writes or assigned commands."
            if recipient
            else "Bind the actual worker first, then prepare this packet again for the bound recipient."
        ),
    }


def pending_packet_confirmations(state: State) -> list[str]:
    return [
        node_id
        for node_id, dispatch in state["nodes"].items()
        if dispatch["status"] in {"reserved", "running"}
        and "packet_receipt" in dispatch
        and not packet_confirmed(dispatch)
    ]
