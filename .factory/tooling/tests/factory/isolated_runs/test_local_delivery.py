"""The real worker wire is a protected, ordered and dispatch-scoped endpoint."""

import json
import os
import select
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from factory.adapters import acpx_adapter
from factory.adapters.acpx_adapter import (
    assignment,
    install_connection,
    prepare_prompt,
    supervisor_prompt,
)
from factory.environment import use_environment
from factory.isolated_runs import linux_supervisor, macos_worker
from factory.isolated_runs.binding import CONTROL, Binding
from factory.runtime.implement_runtime import (
    _attempt_address,
    drive_pilot_attempt,
    record_pilot_answer,
    worker_report_ingress,
)
from factory.runtime.packets.content import PacketDocument, packet_confirmed
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.workflow_core import Invalid, atomic_json, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture

NODE = "write-label"
MARKER = "Long instruction block exact Ω"


class Bridge:
    def __init__(self, stack: ExitStack, source: Path, channel: Path, dispatch: str) -> None:
        self.process = stack.enter_context(
            subprocess.Popen(
                [sys.executable, "-I", str(source), "--mcp-stdio", str(channel), NODE, dispatch],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        )
        stack.callback(self.stop)
        self.sequence = 0

    def stop(self) -> None:
        if self.process.poll() is None:
            assert self.process.stdin is not None
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=5)

    def send(self, action: str, **fields: object) -> int:
        self.sequence += 1
        params = {"name": "factory_dispatch", "arguments": {"action": action, **fields}}
        request = {"jsonrpc": "2.0", "id": self.sequence, "method": "tools/call", "params": params}
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        return self.sequence

    def receive(self, identity: int) -> dict[str, Any]:
        assert self.process.stdout is not None
        assert select.select([self.process.stdout], [], [], 10)[0], "No response from worker bridge"
        line = self.process.stdout.readline()
        frame = json.loads(line)
        assert frame["id"] == identity
        return cast(dict[str, Any], frame.get("result", frame))

    def call(self, action: str, **fields: object) -> dict[str, Any]:
        frame = self.receive(self.send(action, **fields))
        assert not frame.get("isError"), frame
        return cast(dict[str, Any], json.loads(frame["content"][0]["text"]))


@pytest.mark.level("integration")
@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or getattr(os, "getuid", lambda: 0)() == 0,
    reason="protected Unix worker credentials required",
)
@pytest.mark.parametrize(
    "runner",
    [
        pytest.param(
            "native", marks=pytest.mark.skipif(sys.platform != "darwin", reason="native macOS")
        ),
        "acpx",
    ],
)
def test_protected_delivery_and_question_require_actual_receipts(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    runner: str,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    if runner == "acpx":
        fixture.fake_acp()
    (fixture.root / "AGENTS.md").write_text((MARKER + "\n") * 400, encoding="utf-8")
    fixture.init()
    fixture.claim(NODE)
    state = fixture.ledger.read()
    attempt = state["nodes"][NODE]
    dispatch = attempt["dispatch_id"]
    model: str | None = state["config"]["models"][
        state["config"]["profiles"][attempt["profile"]]["model"]
    ]["id"]
    if runner == "native":
        handle = RunSessions(state).acp_name("author")
        bootstrap = macos_worker._prepare_packet(fixture.ledger, NODE).decode()
        source = Path(macos_worker.__file__)
    else:
        prepared = prepare_prompt(fixture.ledger, NODE, pilot_tool=True)
        handle = assignment(state, NODE)[3]
        bootstrap = supervisor_prompt(
            fixture.ledger.read()["nodes"][NODE], Path(prepared["prompt"]).read_bytes()
        )
        source = Path(linux_supervisor.__file__)
    assert MARKER not in bootstrap and dispatch in bootstrap and "read_packet" in bootstrap
    fixture.ledger.bind(NODE, handle, model or "offline", expected_dispatch=dispatch)
    with fixture.ledger.locked():
        state = fixture.ledger.read()
        state["nodes"][NODE]["prompt_submitted"] = True
        fixture.ledger.save(
            state,
            "transport_requested",
            node=NODE,
            dispatch_id=dispatch,
            operation="prompt",
            session=handle,
            operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
        )
    address = _attempt_address(fixture.ledger, NODE)
    with ExitStack() as resources:
        channel = Path(resources.enter_context(tempfile.TemporaryDirectory(dir="/tmp"))) / "s"
        local = sys.platform == "darwin"
        if not local:
            channel.parent.chmod(0o710)
        control = tmp_path / "worker-control"
        control.mkdir()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(fixture.root),
            config_path=state["config"]["_path"],
            task="Offline delivery",
            mode="worktree",
        )
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        resources.enter_context(use_environment({CONTROL: str(control)}))
        ingress = worker_report_ingress(
            fixture.ledger,
            address,
            channel,
            worker_uid=os.getuid(),
            worker_gid=os.getgid(),
            local=local,
        )
        resources.enter_context(ingress)
        bridge = Bridge(resources, source, channel, dispatch)
        foreign = Bridge(resources, source, channel, "f" * 32)
        assert foreign.receive(foreign.send("read_packet", chunk=1))["isError"]
        unauthorized = bridge.receive(
            bridge.send("run_check", check_id="anything", request_id="bad")
        )
        assert unauthorized.get("isError") or unauthorized["error"]["message"] == "Invalid request"
        assert bridge.receive(bridge.send("ask", text="Clarify", request_id="one"))["isError"]
        with patch.object(fixture.ledger, "read", wraps=fixture.ledger.read) as reads:
            first = bridge.call("read_packet", chunk=1)
            assert reads.call_count == 1
        assert first["total"] > 1
        assert bridge.receive(bridge.send("read_packet", chunk=2, received="stale"))["isError"]
        assert not packet_confirmed(fixture.ledger.read()["nodes"][NODE])
        with pytest.raises(Invalid, match="Confirm .* packet"):
            fixture.ledger.finish(NODE, fixture.report(NODE))
        # A disconnected response can be requested again without advancing receipt state.
        with socket.socket(socket.AF_UNIX) as disconnected:
            disconnected.connect(str(channel))
            disconnected.sendall(
                json.dumps(
                    {
                        "action": "read-packet",
                        "node_id": NODE,
                        "dispatch_id": dispatch,
                        "chunk": 1,
                        "received": None,
                    }
                ).encode()
                + b"\n"
            )
        assert bridge.call("read_packet", chunk=1) == first
        assert not packet_confirmed(fixture.ledger.read()["nodes"][NODE])
        part = first
        content = [part["content"]]
        while part["next"] is not None:
            part = bridge.call("read_packet", chunk=part["next"], received=part["acknowledgement"])
            content.append(part["content"])
        saved = PacketDocument.from_value(fixture.stored_packet(NODE))
        assert "".join(content).encode() == saved.content
        assert MARKER in "".join(content)
        # A bounded display may truncate an earlier response after later reads succeeded.
        replay = bridge.call("read_packet", chunk=2, received=first["acknowledgement"])
        assert replay["content"] == content[1]
        assert not packet_confirmed(fixture.ledger.read()["nodes"][NODE])
        assert bridge.receive(
            bridge.send("ack_packet", received=part["acknowledgement"], materials="bad")
        )["isError"]
        ack = {"received": part["acknowledgement"], "materials": part["materials"]}
        receipt = {"dispatch": dispatch, "status": "acknowledged"}
        with patch.object(fixture.ledger, "read", wraps=fixture.ledger.read) as reads:
            assert bridge.call("ack_packet", **ack) == receipt
            assert reads.call_count == 1
        assert bridge.call("ack_packet", **ack) == receipt
        assert packet_confirmed(fixture.ledger.read()["nodes"][NODE])

        def reply() -> None:
            from time import monotonic, sleep

            deadline = monotonic() + 5
            while not (questions := fixture.ledger.read().get("pilot_questions")):
                assert monotonic() < deadline
                sleep(0.03)
            question = next(iter(questions))
            record_pilot_answer(
                fixture.ledger, question, "answer-op", "Specific answer", False, dispatch, 0
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            responder = pool.submit(reply)
            answer = bridge.call("ask", text="Clarify", request_id="one")
            responder.result(timeout=5)
        assert answer["dispatch"] == dispatch and answer["epoch"] == 0
        assert answer["answer"] == "Specific answer"
        fields = {
            "question_id": answer["question"],
            "command_id": answer["command"],
            "proof_file": answer["proof_file"],
        }
        assert bridge.receive(bridge.send("ack_answer", **(fields | {"command_id": "stale"})))[
            "isError"
        ]
        assert bridge.call("ack_answer", **fields)["delivery"] == "accepted"
        assert bridge.call("ack_answer", **fields)["delivery"] == "accepted"
        assert bridge.receive(bridge.send("ask", text="Clarify", request_id="one"))["isError"]
        events = fixture.ledger.read()["events"]
        for event in (
            "pilot_question",
            "pilot_answer_delivery_requested",
            "pilot_answer_accepted",
            "packet_confirmed",
        ):
            assert sum(item["event"] == event for item in events) == 1
        with (
            worker_report_ingress(
                fixture.ledger,
                replace(address, generation=1),
                channel.with_name("old"),
                worker_uid=os.getuid(),
                worker_gid=os.getgid(),
                local=local,
            ),
            ExitStack() as stale,
        ):
            obsolete = Bridge(stale, source, channel.with_name("old"), dispatch)
            assert obsolete.receive(obsolete.send("ack_packet", **ack))["isError"]


@pytest.mark.level("integration")
@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or getattr(os, "getuid", lambda: 0)() == 0,
    reason="protected Unix worker credentials required",
)
@pytest.mark.parametrize("acknowledge", [True, False], ids=["correction", "terminal-without-ack"])
def test_named_dispatch_keeps_session_and_requires_retained_receipt(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    acknowledge: bool,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.fake_acp()
    fixture.config["execution"]["workspace"] = "shared"
    profile = fixture.config["profiles"]["middle-implementer-zcode"]
    profile["mcp"] = ["factory.factory_dispatch"]
    profile.pop("escalation", None)
    fixture.config["acpx"]["connections"]["zcode"]["continuing_session"] = True
    install_connection(fixture.config, fixture.root, "zcode")
    (fixture.root / "AGENTS.md").write_text((MARKER + "\n") * 400)
    fixture.init()
    ledger = fixture.ledger
    model = fixture.config["models"][profile["model"]]["id"]
    created: list[str] = []
    prompts: list[Path] = []
    offered: list[str] = []
    contents: list[str] = []
    retained: str | None = None

    def external_client(argv: list[str], **io: Any) -> subprocess.CompletedProcess[str]:
        nonlocal retained
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="0.21.1\n")
        if argv[-3:-1] == ["new", "--name"]:
            created.append(argv[-1])
        elif argv[-2] == "show":
            io["stdout"].write(
                json.dumps(
                    {
                        "name": argv[-1],
                        "cwd": str(fixture.root),
                        "closed": False,
                        "acpxRecordId": "client-record",
                        "acpSessionId": "peer-session",
                        "acpx": {"current_model_id": model},
                        "agentCapabilities": {"loadSession": True},
                    }
                )
            )
        elif "prompt" in argv:
            config = Path(argv[argv.index("--mcp-config") + 1])
            prompts.append(config)
            (tool,) = json.loads(config.read_bytes())["mcpServers"]
            assert tool["args"][-1] == "--named-packet"
            dispatch = ledger.read()["nodes"][NODE]["dispatch_id"]
            with ExitStack() as stack:
                bridge = Bridge(
                    stack, Path(tool["args"][1]), Path(tool["args"][3]), "--named-packet"
                )
                if retained is not None:
                    stale = bridge.send(
                        "read_packet",
                        dispatch_id=offered[-1],
                        chunk=1,
                        retained_ack=retained,
                    )
                    assert bridge.receive(stale)["isError"]
                    missing = bridge.send("read_packet", dispatch_id=dispatch, chunk=1)
                    assert bridge.receive(missing)["isError"]
                    assert "packet_file" not in ledger.read()["nodes"][NODE]
                offered.append(dispatch)
                reading = {"retained_ack": retained} if retained else {}
                packet = bridge.call("read_packet", dispatch_id=dispatch, chunk=1, **reading)
                chunks = [packet["content"]]
                while packet["next"] is not None:
                    packet = bridge.call(
                        "read_packet",
                        dispatch_id=dispatch,
                        chunk=packet["next"],
                        received=packet["acknowledgement"],
                    )
                    chunks.append(packet["content"])
                contents.append("".join(chunks))
                retained = packet["acknowledgement"]
                if acknowledge:
                    bridge.call(
                        "ack_packet",
                        dispatch_id=dispatch,
                        received=retained,
                        materials=packet["materials"],
                    )
        else:
            assert argv[-2] == "close"
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(
        acpx_adapter,
        "subprocess",
        SimpleNamespace(run=external_client, DEVNULL=subprocess.DEVNULL),
    )
    drive_pilot_attempt(ledger, NODE)
    first = ledger.read()["nodes"][NODE]
    if not acknowledge:
        assert first["status"] == "unknown" and not packet_confirmed(first)
        assert first["reason"] == "Named ACP worker did not acknowledge the assignment packet"
        assert MARKER in contents[0]
        drive_pilot_attempt(ledger, NODE)
        with pytest.raises(Invalid, match="never resend an uncertain turn"):
            acpx_adapter.run_operation(
                ledger, NODE, "prompt", expected_dispatch=first["dispatch_id"]
            )
        assert ledger.read()["nodes"][NODE] == first
        assert len(prompts) == 1
        returned = [
            event
            for event in ledger.read()["events"]
            if event["event"] == "transport_returned" and event.get("operation") == "prompt"
        ]
        assert len(returned) == 1 and returned[0]["exit_code"] == 0
        acpx_adapter.run_operation(ledger, NODE, "close", expected_dispatch=first["dispatch_id"])
        return
    assert first["status"] == "unknown" and packet_confirmed(first)
    ledger.resolve(NODE, "running", "Fixture confirms original worker reached its terminal result.")
    ledger.finish(NODE, fixture.report(NODE))
    fixture.verify()
    judge = "review-label"
    fixture.start(judge)
    ledger.finish(
        judge,
        fixture.report(
            judge,
            "FAIL",
            verdict="NEEDS_WORK",
            findings=[
                {
                    "id": "REV-1",
                    "status": "open",
                    "blocking": True,
                    "owner_role": "implementer",
                    "summary": "Fix the literal label.",
                    "evidence": "Observed in the controlled source.",
                }
            ],
        ),
    )
    failed = ledger.read()["nodes"][judge]
    ledger.correct(
        NODE,
        {
            "author_dispatch_id": first["dispatch_id"],
            "evidence_node": judge,
            "evidence_dispatch_id": failed["dispatch_id"],
            "cause": "review",
            "kind": "quality",
            "reason": "Controlled label defect.",
            "terminal_evidence": failed["report_ref"]["sha256"],
            "handoff": "Fix the controlled label.",
        },
    )
    drive_pilot_attempt(ledger, NODE)
    second = ledger.read()["nodes"][NODE]
    assert second["status"] == "unknown" and packet_confirmed(second)
    assert len(created) == 1 and len(prompts) == 2 and prompts[0] == prompts[1]
    assert MARKER in contents[0] and MARKER not in contents[1]
    assert fixture.stored_packet(NODE)["correction_delivery"]["parent"] == first["packet_file"]
    assert acpx_adapter.run_operation(
        ledger, NODE, "prompt", expected_dispatch=second["dispatch_id"]
    )["replayed"]
    assert len(contents) == 2
    assert (
        acpx_adapter.run_operation(ledger, NODE, "close", expected_dispatch=second["dispatch_id"])[
            "exit_code"
        ]
        == 0
    )
    assert not prompts[0].exists()
