"""Pinned review evidence uses the actual candidate and registered execution."""

import base64
import random
import subprocess
from typing import Any

import pytest

from factory.database.sqlite import workflow_db
from factory.review import local_snapshot
from factory.review.protocol.diff import patch_bytes, patch_text
from factory.runtime.contracts import PacketRef, State
from factory.runtime.history.document import render
from factory.runtime.packets.content import packet_confirmed
from factory.runtime.scheduling.assignment import dependency_results
from factory.runtime.scheduling.judge_evidence import capture
from factory.runtime.transitions.packets import prepare_packet
from factory.runtime.workflow_core import Invalid, digest
from tests.factory.runtime.commands.test_selection_evidence import registered_fixture, run_selected
from tests.factory.runtime.workflow_fixture import WorkflowFixture

LARGE_CHANGE = "after-" + "x" * 70_000


class GitFixture(WorkflowFixture):
    product_change: bytes | None = (LARGE_CHANGE + "\n").encode()

    def init(self) -> State:
        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()

        (self.root / "lib/example.dart").write_text("before\n")
        (self.root / "private.txt").write_text("secret\n")
        git("init", "--quiet", "-b", "main")
        git("add", "lib", "private.txt", "AGENTS.md")
        git(
            "-c",
            "user.email=fixture@invalid",
            "-c",
            "user.name=Fixture",
            "commit",
            "--quiet",
            "-m",
            "base",
        )
        self.base = git("rev-parse", "HEAD")
        return super().init()

    def start(self, node: str, handle: str | None = None) -> None:
        super().start(node, handle)
        if node == "write-label":
            if self.product_change is not None:
                (self.root / "lib/example.dart").write_bytes(self.product_change)
            (self.root / "private.txt").write_text("private dirty\n")


def read_bound_packet(
    f: GitFixture, node: str, recipient: str
) -> tuple[PacketRef, dict[str, Any], bytes]:
    bootstrap = prepare_packet(f.ledger, node, pilot_tool=True)
    meta = f.ledger.read()["nodes"][node]["packet_file"]
    parts: list[str] = []
    ordinal: int | None = 1
    ack: str | None = None
    while ordinal is not None:
        chunk = f.ledger.read_packet(node, meta, ordinal, ack, recipient=recipient)
        parts.append(chunk["content"])
        ordinal = chunk["next"]
        ack = chunk["acknowledgement"]
    assert len(parts) == chunk["total"]
    delivered = "".join(parts).encode("utf-8")
    assert digest(delivered) == bootstrap["sha256"]
    return meta, chunk, delivered


@pytest.mark.level("integration")
def test_pinned_judge_receives_large_scoped_diff_and_receipt(
    request: pytest.FixtureRequest,
) -> None:
    f = GitFixture(request.addfinalizer)
    f.enable_verifier()
    registered_fixture(f, "valid")
    result = run_selected(f)
    assert result["result"] == "PASS"
    recipient = "bound-judge"
    f.start("review-label", recipient)
    state = f.ledger.read()
    assert state["final_review"]["base_sha"] == f.base
    node = next(n for n in state["graph"]["nodes"] if n["id"] == "review-label")
    evidence = capture(state, node, dependency_results(state, node))
    assert evidence is not None
    assert "-before\n" in evidence["diff"]
    assert "+" + LARGE_CHANGE + "\n" in evidence["diff"]
    assert "diff_base64" not in evidence
    assert "private" not in str(evidence)
    [receipt] = evidence["receipts"]
    assert receipt["execution_id"] == result["execution_id"]
    assert (
        receipt["files"]["lib/example.dart"]
        == (state["executions"][result["execution_id"]]["files"]["lib/example.dart"])
    )
    assert receipt["selection"]["completed"] == 1
    assert receipt["selection"]["files"] == ["test_focused.py"]
    meta, chunk, delivered = read_bound_packet(f, "review-label", recipient)
    assert chunk["total"] > 1
    assert render({"judge_evidence": evidence}) in delivered
    assert b"private.txt" not in delivered
    assert b"private dirty" not in delivered
    f.ledger.confirm_packet(
        "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient=recipient
    )
    assert packet_confirmed(f.ledger.read()["nodes"]["review-label"])

    (f.root / "lib/example.dart").write_text("stale\n")
    with pytest.raises(Invalid, match="invalidated"):
        capture(state, node, dependency_results(state, node))
    state["final_review"]["base_sha"] = None
    assert capture(state, node, dependency_results(state, node)) is None


@pytest.mark.level("integration")
@pytest.mark.parametrize("missing", [False, True])
def test_judge_keeps_binary_sides_once_outside_the_mixed_patch(
    request: pytest.FixtureRequest,
    missing: bool,
) -> None:
    binary = b"\0" + random.Random(42).randbytes(262_144)
    previous = binary if missing else b"\0old contents"
    assets = ["lib/old", "lib/archive.zip", "lib/tool.exe"]

    class Assets(GitFixture):
        product_change = b"caf\xe9\n"

        def start(self, node: str, handle: str | None = None) -> None:
            super().start(node, handle)
            if node == "write-label":
                (self.root / assets[0]).unlink()
                for name in assets[1:]:
                    (self.root / name).write_bytes(binary)

    f = Assets(request.addfinalizer)
    (f.root / assets[0]).write_bytes(previous)
    f.g["tasks"]["label"]["scope"].extend(assets)
    next(n for n in f.g["nodes"] if n["id"] == "write-label")["owns"].extend(assets)
    f.enable_verifier()
    registered_fixture(f, "valid")
    assert run_selected(f)["result"] == "PASS"
    f.start("review-label", "judge")
    evidence = f.ledger.packet("review-label")["judge_evidence"]
    compact = base64.b64decode(evidence["diff_base64"], validate=True)
    assert b"+caf\xe9\n" in compact
    assert b"GIT binary patch" not in compact and len(compact) < 2048
    # Standalone Review keeps its replayable source, including old and new binary sides.
    replay = {"local_snapshot": local_snapshot.capture(f.root, base=f.base, scope=assets)}
    assert b"GIT binary patch" in patch_bytes(replay)
    view = patch_text(replay, only=set(assets[1:]))
    assert view.count("Binary files differ") == 2 and len(view) < 1024
    assert assets[0] not in view
    meta, chunk, delivered = read_bound_packet(f, "review-label", "judge")
    assert render({"judge_evidence": evidence}) in delivered
    manifest = evidence["binary"]
    side = {"mode": "100644", "sha256": digest(binary)}
    assert manifest["files"] == {
        assets[0]: {"old": {**side, "sha256": digest(previous)}, "new": None},
        assets[1]: {"old": None, "new": side},
        assets[2]: {"old": None, "new": side},
    }
    run = meta["run_id"]
    name = f"{manifest['directory']}/{digest(binary)}"
    history = f.ledger.history
    old_name = f"{manifest['directory']}/{digest(previous)}"
    assert {a["path"] for a in history.listing(f.root, run) if a["kind"] == "attachment"} == {
        name,
        old_name,
    }
    if not missing:
        f.ledger.confirm_packet(
            "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient="judge"
        )
        assert packet_confirmed(f.ledger.read()["nodes"]["review-label"])
        f.ledger.finish("review-label", f.report("review-label", verdict="APPROVE"))
        f.ledger.archive("cancelled", "Fixture ended after review")
        history.export(f.root, run, old_name, f.root / "before")
        assert (f.root / "before").read_bytes() == previous
        history.export(f.root, run, name, f.root / "after")
        assert (f.root / "after").read_bytes() == binary
        return
    history.export(f.root, run, name, f.root / "copy")
    assert (f.root / "copy").read_bytes() == binary
    (f.root / assets[1]).write_bytes(binary[:-1])
    with pytest.raises(Invalid, match="invalidated|Judge evidence changed"):
        f.ledger.confirm_packet(
            "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient="judge"
        )
    (f.root / assets[1]).write_bytes(binary)
    with workflow_db.database(f.root) as db:
        db.execute("DELETE FROM artifacts WHERE run_id=? AND path=?", (run, name))
    with pytest.raises(Invalid, match="attachment"):
        f.ledger.confirm_packet(
            "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient="judge"
        )
    assert not packet_confirmed(f.ledger.read()["nodes"]["review-label"])
    f.ledger.unknown("review-label", "Lost attachment")
    f.ledger.resolve("review-label", "blocked", "Fixture stopped")
    with pytest.raises(Invalid, match="attachment"):
        f.ledger.archive("cancelled", "Missing evidence")


@pytest.mark.level("integration")
def test_bound_judge_receives_exact_non_utf8_git_text_patch(request: pytest.FixtureRequest) -> None:
    f = GitFixture(request.addfinalizer)
    f.enable_verifier()
    changed = b"caf\xe9\n"
    f.product_change = changed
    registered_fixture(f, "valid")
    result = run_selected(f)
    assert result["result"] == "PASS"
    recipient = "bound-judge"
    f.start("review-label", recipient)
    meta, chunk, delivered = read_bound_packet(f, "review-label", recipient)
    evidence = f.stored_packet("review-label")["judge_evidence"]
    exact = base64.b64decode(evidence["diff_base64"], validate=True)
    original = local_snapshot.capture(f.root, base=f.base, scope=["lib/example.dart"])
    assert exact == base64.b64decode(original["diff_base64"])
    assert b"+" + changed in exact
    assert r"+caf\xe9" in evidence["diff"]
    assert render({"judge_evidence": evidence}) in delivered
    assert [receipt["execution_id"] for receipt in evidence["receipts"]] == [result["execution_id"]]
    f.ledger.confirm_packet(
        "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient=recipient
    )
    assert packet_confirmed(f.ledger.read()["nodes"]["review-label"])


@pytest.mark.level("integration")
def test_integration_judge_keeps_superseded_shared_file_receipts_as_history(
    request: pytest.FixtureRequest,
) -> None:
    f = GitFixture(request.addfinalizer)
    f.enable_verifier()
    first_candidate = b"first version\n"
    f.product_change = first_candidate
    f.batch()
    f.register_checks(*f.verification_commands)
    f.init()
    f.start("write-label")
    f.ledger.finish("write-label", f.report("write-label"))
    first = f.verify("verify-label")
    assert first["outcome"] == "PASS"
    f.ledger.accept("accept-label")

    candidate = b"integrated version\n"
    f.start("write-second")
    (f.root / "lib/example.dart").write_bytes(candidate)
    f.ledger.finish("write-second", f.report("write-second"))
    assert f.verify("verify-second")["outcome"] == "PASS"
    f.ledger.accept("accept-second")
    final = f.verify("verify-all")
    assert final["outcome"] == "PASS"

    recipient = "bound-judge"
    f.start("review-all", recipient)
    meta, chunk, _ = read_bound_packet(f, "review-all", recipient)
    packet = f.stored_packet("review-all")
    state = f.ledger.read()
    [first_id] = first["receipts"].values()
    assert packet["dependency_results"]["verify-label"]["verification_receipts"] == [
        state["executions"][first_id]["result"]
    ]
    assert state["executions"][first_id]["files"]["lib/example.dart"] == digest(first_candidate)
    evidence = packet["judge_evidence"]
    [final_id] = final["receipts"].values()
    [receipt] = evidence["receipts"]
    assert receipt["execution_id"] == final_id
    assert receipt["files"]["lib/example.dart"] == digest(candidate)
    assert "+integrated version\n" in evidence["diff"]
    f.ledger.confirm_packet(
        "review-all", meta, chunk["acknowledgement"], chunk["materials"], recipient=recipient
    )
    assert packet_confirmed(f.ledger.read()["nodes"]["review-all"])


@pytest.mark.level("integration")
def test_clean_scope_rejects_stale_declared_input_at_bound_confirmation(
    request: pytest.FixtureRequest,
) -> None:
    f = GitFixture(request.addfinalizer)
    f.enable_verifier()
    f.product_change = None
    registered_fixture(f, "valid")
    result = run_selected(f)
    assert result["result"] == "PASS"
    recipient = "bound-judge"
    f.start("review-label", recipient)
    meta, chunk, _ = read_bound_packet(f, "review-label", recipient)
    assert "judge_evidence" not in f.stored_packet("review-label")

    declared_input = f.root / "declared-policy.txt"
    original = declared_input.read_bytes()
    declared_input.write_bytes(original + b" changed")
    with pytest.raises(Invalid, match="Runner evidence invalidated by later write"):
        f.ledger.confirm_packet(
            "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient=recipient
        )
    assert not packet_confirmed(f.ledger.read()["nodes"]["review-label"])

    declared_input.write_bytes(original)
    f.ledger.confirm_packet(
        "review-label", meta, chunk["acknowledgement"], chunk["materials"], recipient=recipient
    )
    assert packet_confirmed(f.ledger.read()["nodes"]["review-label"])
