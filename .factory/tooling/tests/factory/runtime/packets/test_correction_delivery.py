"""Exercise retained and replaced assignments through frozen packets and SQLite ACKs."""

from copy import deepcopy
from dataclasses import replace
from typing import Any

import pytest

from factory.database.sqlite import workflow_db
from factory.project.profile_rules import required_checks
from factory.runtime.contracts import PacketRef
from factory.runtime.history.document import render
from factory.runtime.packets.content import (
    PACKET_REFERENCE,
    PacketDocument,
    acknowledgement,
    packet_chunks,
    packet_confirmed,
)
from factory.runtime.packets.delivery import VerifiedContinuity
from factory.runtime.transitions.packets import prepare_packet
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture

AUTHOR = "write-label"
JUDGE = "review-label"
FINDING = "The label drops the literal marker: ⚠ keep this evidence."
PIN_HEADING = "The accepted replacement includes the exact heading: Ω"
CURRENT_PIN = PIN_HEADING + "\n" + "A new byte-exact requirement.\n" * 480


def _prepare(
    f: WorkflowFixture, proof: VerifiedContinuity | None = None
) -> tuple[PacketRef, dict[str, Any]]:
    result = prepare_packet(
        f.ledger, AUTHOR, with_diagnostics=True, continuity=proof, pilot_tool=True
    )
    bootstrap = result["bootstrap"]
    assert bootstrap["recipient"] == _recipient(f)
    ref = PACKET_REFERENCE.validate_python(
        {key: bootstrap[key] for key in PacketRef.__required_keys__}
    )
    return ref, result["diagnostics"]


def _recipient(f: WorkflowFixture) -> str:
    return f.ledger.read()["nodes"][AUTHOR]["handle"]


def _deliver(
    f: WorkflowFixture, packet: PacketRef, *, first: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    part = first or f.ledger.read_packet(AUTHOR, packet, 1, recipient=_recipient(f))
    content = [part["content"]]
    while part["next"] is not None:
        part = f.ledger.read_packet(
            AUTHOR, packet, part["next"], part["acknowledgement"], recipient=_recipient(f)
        )
        content.append(part["content"])
    return "".join(content), part


def _confirm(f: WorkflowFixture, packet: PacketRef, last: dict[str, Any]) -> None:
    f.ledger.confirm_packet(
        AUTHOR, packet, last["acknowledgement"], last["materials"], recipient=_recipient(f)
    )


def _scenario(
    request: pytest.FixtureRequest, *, escalate: bool = False
) -> tuple[WorkflowFixture, PacketRef, dict[str, Any]]:
    f = WorkflowFixture(request.addfinalizer)
    f.require_fixture_review()
    f.fixture_policy += """gates:
- id: expanded-verify
  at: [implement.verify]
  checks:
  - id: expanded-label
    kind: static
    level: slice
    for:
      paths_any: [lib/supplement.dart]
    method: Check the supplementary label.
    execution:
      argv: [test, -s, lib/supplement.dart]
      cwd: .
      inputs: [lib/supplement.dart]
      timeout_seconds: 10
"""
    (check,) = f.verification_commands
    f.register_checks(
        {**check, "execution": {**check["execution"], "inputs": ["lib/supplement.dart"]}}
    )
    (f.root / "lib/supplement.dart").write_text("Fixture supplementary label.")
    if escalate:
        profile = f.config["profiles"]["implementer"]
        profile["escalation"] = {"to": "senior-implementer", "after_failed_attempts": 1}
    (f.root / "AGENTS.md").write_text("Common exact instructions. Ж🙂\n" * 600)
    (f.root / "pin.md").write_text("Original pin.\n")
    (f.root / "removed.md").write_text("Obsolete and distinct mandatory reading.\n")
    f.g["nodes"][0]["read"] = ["pin.md", "removed.md"]
    f.init()
    f.start(AUTHOR)
    original, stats = _prepare(f)
    text, last = _deliver(f, original)
    assert stats["chunks"] == last["total"] > 2
    assert stats["bytes"] == stats["delivery_bytes"] == len(text.encode())
    _confirm(f, original, last)
    f.ledger.finish(AUTHOR, f.report(AUTHOR))
    assert f.verify()["outcome"] == "PASS"
    f.start(JUDGE)
    f.ledger.finish(
        JUDGE,
        f.report(
            JUDGE,
            "FAIL",
            verdict="NEEDS_WORK",
            findings=[
                {
                    "id": "REV-1",
                    "status": "open",
                    "blocking": True,
                    "owner_role": "implementer",
                    "summary": FINDING,
                    "evidence": "Observed in the changed label.",
                }
            ],
        ),
    )
    judge = f.ledger.read()["nodes"][JUDGE]
    result = f.ledger.correct(
        AUTHOR,
        {
            "author_dispatch_id": original["dispatch_id"],
            "evidence_node": JUDGE,
            "evidence_dispatch_id": judge["dispatch_id"],
            "cause": "review",
            "kind": "quality",
            "reason": FINDING,
            "terminal_evidence": judge["report_ref"]["sha256"],
            "handoff": "Correct the identified label while preserving its markers.",
        },
    )
    assert result["decision"] == ("escalate" if escalate else "retry")
    revised = deepcopy(f.ledger.read()["graph"])
    task = revised["tasks"]["label"]
    task["scope"].append("lib/supplement.dart")
    task["required_checks"].extend(
        check
        for check in required_checks(f.config["_project"]["data"], task)
        if check["id"] == "expanded-label"
    )
    author = next(n for n in revised["nodes"] if n["id"] == AUTHOR)
    author["read"] = ["pin.md"]
    author["owns"].append("lib/supplement.dart")
    (f.root / "pin.md").write_text(CURRENT_PIN)
    f.ledger.reintake(
        revised, "New approved pin and read scope", "fixture authorization", documents=["pin.md"]
    )
    f.start(AUTHOR)
    return f, original, last


def _proof(f: WorkflowFixture, parent: PacketRef) -> VerifiedContinuity:
    return VerifiedContinuity(
        parent, f.ledger.read()["nodes"][AUTHOR]["dispatch_id"], _recipient(f), 0
    )


@pytest.mark.level("integration")
def test_compact_correction_reconstructs_mandatory_material_and_checks_exact_ack(
    request: pytest.FixtureRequest,
) -> None:
    f, original, previous_ack = _scenario(request)
    packet, stats = _prepare(f, _proof(f, original))
    saved = f.stored_packet(AUTHOR)
    old_raw = f.ledger.history.document(
        f.root, original["run_id"], original["path"], original["sha256"], "packet"
    )
    assert isinstance(old_raw, dict)
    old = {entry["path"]: entry for entry in old_raw["instructions"]}
    current = {entry["path"]: entry for entry in saved["instructions"]}
    delivery = saved["correction_delivery"]
    additions = {
        path: entry for path, entry in current.items() if path not in delivery["retained_paths"]
    }
    reconstructed = {
        **{path: old[path] for path in delivery["retained_paths"]},
        **additions,
    }
    assert reconstructed == current
    assert delivery["removed_paths"] == sorted(old.keys() - current.keys())
    assert str(f.root / "removed.md") in delivery["removed_paths"]
    assert str(f.root / "pin.md") in additions
    assert current[str(f.root / "pin.md")]["sha256"] == digest(CURRENT_PIN.encode())
    assert packet["sha256"] == digest(render(saved))
    assert stats["delivery_bytes"] < len(
        render({k: v for k, v in saved.items() if k != "correction_delivery"})
    )
    assert stats["retained_instruction_bytes"] >= len((f.root / "AGENTS.md").read_bytes())
    assert "expanded-label" in saved["regression_check_ids"]
    assert "expanded-label" not in old_raw["regression_check_ids"]
    assert not saved.get("check_commands")
    state = f.ledger.read()
    verify = next(n for n in state["graph"]["nodes"] if n["stage"] == "verify")
    assert {"id": "expanded-verify", "at": "implement.verify", "checks": ["expanded-label"]} in (
        f.ledger.finish_requirements(state, verify)["gates"]
    )
    assert saved["review_findings"]["REV-1"]["summary"] == FINDING

    # Reload the process and reject a reissued bootstrap without a fresh adapter observation.
    f.ledger = Ledger(f.root)
    with pytest.raises(Invalid, match="same verified retained context"):
        _prepare(f)
    assert _prepare(f, _proof(f, original)) == (packet, stats)
    wire = packet_chunks(PacketDocument.from_value(saved).delivery_content())
    assert stats["chunks"] == len(wire) > 2
    first = f.ledger.read_packet(AUTHOR, packet, 1, recipient=_recipient(f))
    with pytest.raises(Invalid, match="was not served in order"):
        f.ledger.read_packet(AUTHOR, packet, 3, acknowledgement(packet, _recipient(f), wire, 2))
    with pytest.raises(Invalid, match="preceding chunk"):
        f.ledger.read_packet(AUTHOR, packet, 2, previous_ack["acknowledgement"])
    with pytest.raises(Invalid, match="recipient mismatch"):
        f.ledger.read_packet(AUTHOR, packet, 2, first["acknowledgement"], recipient="different")
    with pytest.raises(Invalid, match="final chunk"):
        _confirm(f, packet, first)
    with pytest.raises(Invalid, match="Confirm native packet"):
        f.ledger.finish(AUTHOR, f.report(AUTHOR))
    text, last = _deliver(f, packet, first=first)
    assert "Common exact instructions." not in text
    assert PIN_HEADING in text and "expanded-label" in text and FINDING in text
    assert len(text.encode()) == stats["delivery_bytes"]
    assert last["total"] == stats["chunks"]
    with pytest.raises(Invalid, match="bootstrap mismatch"):
        _confirm(f, original, last)
    with pytest.raises(Invalid, match="final chunk"):
        _confirm(f, packet, {**last, "acknowledgement": previous_ack["acknowledgement"]})
    _confirm(f, packet, last)
    _confirm(f, packet, last)
    assert packet_confirmed(f.ledger.read()["nodes"][AUTHOR])
    ready = f.ledger.read()["nodes"][AUTHOR]
    assert ready["confirmed_packet_sha256"] == packet["sha256"]


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "reason", ["context-lost", "stale-epoch", "swapped-parent", "missing-ack", "senior"]
)
def test_unproven_context_gets_self_contained_packet(
    request: pytest.FixtureRequest, reason: str
) -> None:
    f, original, _ = _scenario(request, escalate=reason == "senior")
    observed = _proof(f, original)
    proof: VerifiedContinuity | None = observed
    if reason == "context-lost":
        proof = None
    elif reason == "stale-epoch":
        proof = replace(observed, epoch=1)
    elif reason == "swapped-parent":
        proof = replace(observed, parent={**original, "sha256": "f" * 64})
    elif reason == "missing-ack":
        with workflow_db.database(f.root) as db:
            db.execute("DELETE FROM packet_deliveries")
    packet, stats = _prepare(f, proof)
    current = f.stored_packet(AUTHOR)
    assert "correction_delivery" not in current
    assert stats["retained_instruction_bytes"] == 0
    assert stats["delivery_bytes"] == stats["bytes"]
    text, last = _deliver(f, packet)
    assert "Common exact instructions." in text and PIN_HEADING in text
    assert FINDING in text and original["dispatch_id"] in text
    _confirm(f, packet, last)
    assert packet_confirmed(f.ledger.read()["nodes"][AUTHOR])
    if reason == "senior":
        assert f.ledger.read()["nodes"][AUTHOR]["profile"] == "senior-implementer"
        assert _recipient(f) != "handle-author"


@pytest.mark.level("integration")
def test_missing_reviewer_document_blocks_packet_before_prepare(
    request: pytest.FixtureRequest,
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    f.require_fixture_review()
    next(n for n in f.g["nodes"] if n["id"] == JUDGE)["read"] = ["missing-review.md"]
    f.init()
    f.start(AUTHOR)
    f.ledger.finish(AUTHOR, f.report(AUTHOR))
    assert f.verify()["outcome"] == "PASS"
    f.start(JUDGE)
    with pytest.raises(Invalid, match=r"missing-review\.md"):
        f.ledger.prepare_packet(JUDGE)
    assert "packet_file" not in f.ledger.read()["nodes"][JUDGE]
